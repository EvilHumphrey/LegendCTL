# Changelog

## v3.0.2 — 2027-01-02

A new app that looks like the web version, works with all four profiles on the
controller, and sends nothing until you press Apply. Release notes:
[v3.0.2](docs/release-notes/RELEASE_NOTES_v3.0.2.md). v3.0.0 and v3.0.1 builds were prepared but never published.

- New pages with a picture of the controller, in a dark and a light look.
- All four profiles on the controller can be looked at, changed and switched to.
- The extra buttons show what they're set to. Macros and keyboard keys made in the
  ZD app are shown and kept, and LegendCTL asks before it replaces one.
- One Apply button sends all changes together, saves a restore point first and reads
  everything back. It stops if another app changed one of those settings meanwhile.
- Stick Check measures both sticks and triggers in about a minute. It replaces
  Health Report, Readiness Check and Modules.
- Live Input replaces Live Verify. New Controller Guide. Import is on the Profiles page.
- Loading a saved profile fills in the pages, and Apply sends it.
- Only one copy of LegendCTL runs at a time.
- Gone: Home, Controller, Device vs Profile, the old Buttons, Sticks and Triggers
  pages, the Wear Ledger page and the Developer tab. Their files stay on your PC.
- Web version: dark and light, changes you hadn't applied can be brought back, and
  the press and gap times of extra buttons are gone, because they did nothing.
- Builds use Python 3.14.11 and urllib3 2.8.1.

## v2.6.8 — 2027-01-01

Six buttons had each other's names, and applying a profile could replace a
macro. Release notes: [v2.6.8](docs/release-notes/RELEASE_NOTES_v2.6.8.md).

- LT, RT, Back, Start, LS and RS now have the right names. Extra buttons in a
  saved profile are kept by name, so applying or importing one that may have the
  old names says which to check.
- Apply, Restore, Retry and Safe Import leave an ordinary button alone when
  LegendCTL sees that it holds a macro, keyboard key or button combo, and name it.
  Macros on the extra buttons aren't protected.
- Saved profiles and restore points leave those ordinary buttons out. Macros and
  keyboard keys used to make files LegendCTL couldn't open, and combos were saved
  as one button.
- A button or light that doesn't answer the check after a write counts as not
  confirmed, not as a different value.
- The compatibility report no longer counts several results that wrote nothing as
  writes.

## v2.6.7 — 2026-12-30

Fixes for settings being overwritten and for the app getting stuck. Release
notes: [v2.6.7](docs/release-notes/RELEASE_NOTES_v2.6.7.md).

- Settings are sent further apart, because the controller can ignore one that
  arrives too soon after the last. Applying a full profile takes a few seconds
  longer.
- Changing the USB polling rate keeps the two values the controller stores
  after it, instead of overwriting them.
- The app limits how long it waits for a write, so a controller that stops
  answering no longer keeps it waiting until it is unplugged. A read that returns
  nothing counts as failed.
- After a failed read, a Safe Import or an edit on the Controller page, old
  values are no longer kept as if they were current or saved to a profile.
- Live Verify's deadzone sliders follow each completed settings read unless an
  edit is still settling, and an edit still waiting to be sent can't undo a newer
  profile Apply, Restore or Safe Import.
- When the controller never answers, the app suggests checking for firmware
  older than 1.18.
- Health Check, Readiness Check and Module checks use the controller slot
  chosen in Live Verify. The exported Health Report names the last-applied
  profile.
- Release builds stop if a scan of the app's own source finds known
  input-injection calls or automation imports.
- Unused code was removed.

## v2.6.6 — 2026-11-03

Security and privacy maintenance. Release notes:
[v2.6.6](docs/release-notes/RELEASE_NOTES_v2.6.6.md).

## v2.6.4 — 2026-10-17

Includes the maintenance changes listed under the unpublished v2.6.3 build
below. Release notes: [v2.6.4](docs/release-notes/RELEASE_NOTES_v2.6.4.md).

- Restore Points replaces the footer's previous manual-setting message when a
  restore begins and reports the actual restore outcome afterward. Refreshing or
  changing screens no longer brings back the older message.

## v2.6.3 — Not published

Superseded by v2.6.4 before publication. These maintenance changes
since v2.6.2 are included in v2.6.4; v2.6.3 was not a published release.

- Controller reconnects hydrate the correct controls from fresh readback;
  disconnected settings are hidden and unread deadzones cannot be applied.
- Manual deadzone, step-size and polling-rate readback updates saved-profile
  values without requiring a separate Read. Saving waits for pending changes
  and confirmation instead of saving an older cached value.
- Step-size number entry and plus/minus controls edit a draft. Only Apply Step
  Size writes it; profile saving refuses an unapplied draft.
- Controller operations retain device identity across asynchronous work and
  disconnect/reconnect boundaries. Pending-consent and busy guards prevent
  competing writes; Last Applied state remains tied to the intended device.
  Unconfirmed 8 kHz writes are not presented as verified changes.
- Safe Import hardens local file handling, validates malformed profile data,
  bounds classification work before preview, and safely displays malformed
  Unicode field names. Profile storage publishes new files atomically.
- Safe Import restores its preview after the file picker returns or is cancelled.
  Restore recovery and snapshot handoff handle incomplete or malformed stored
  data more carefully.
- Restore confirmation now binds to the reviewed snapshot content. Write-only
  paddle changes disclose exact slots and targets and require explicit consent.
  Attempt summaries are stored separately without rewriting snapshot settings.
- Restore and profile verification require successful writer receipts as well as
  matching readable values. Missing receipts cannot count as verified writes.
- Settings reads reject malformed percentages, inversion flags, trigger ranges
  and modes, and incomplete replies; unread categories remain unverified.
- Diagnostic exports sanitize nested JSON, text, clipboard output and archive
  names. Unsafe or colliding archive entries are rejected before output is opened.
- Local release builds use an immutable Git source export, record its full commit
  and artifact hashes, preserve existing output, and no longer refresh local
  installs or shortcuts. See [build provenance](docs/BUILD_PROVENANCE.md).
- Installer builds verify the pinned compiler inputs. Installation enforces the
  managed Program Files destination and rejects redirected paths or conflicting
  prior registrations; it assumes normal protected Program Files permissions.
- Python release dependencies are transitively pinned with SHA-256 hashes,
  installed from a verified wheelhouse offline, and audited in the build
  environment. Build/audit dependencies and pinned CI actions were refreshed;
  a weekly dependency audit supplements pull-request checks.
- Documentation and English, Simplified Chinese, and Korean trust wording more
  closely describe existing read-back and profile behavior. Gated post-publication
  Winget automation verifies installer checksums and build provenance before
  submission; its presence does not mean catalog submission is enabled.

## v2.6.2 — 2026-07-19

Verification and localization release on top of v2.6.1.

- **Profile Apply now checks every readable value it writes by read-back.** Apply runs the same post-apply read-back sweep
  as Restore and Safe Import: every readable value it writes is read back and compared against
  what was sent, with a per-field "Verification details" view and a three-state result line
  (all confirmed / N couldn't be verified / mismatch reported as fact). Write-only fields are
  reported as sent, not verified. A verification pass that fails now reports every written field
  as could-not-verify instead of presenting an unqualified success; failed writes are never
  counted as "written but unconfirmed", and "all changes confirmed" requires zero write failures.
- **Trust wording widened to match, in every shipped language.** The first-connect trust card,
  About disclaimer, Diagnostics trust panel and Trust Matrix "Applied changes" row now state the
  full read-back scope consistently (v2.6.1 named the narrower step-size-and-lighting scope,
  which was accurate then).
  The "Applied changes" row remains a "Verification policy" statement, not per-apply evidence.
  The new Apply verification strings are fully localized in Simplified Chinese and passed the
  v2.6.2 zh-CN key, placeholder, and honesty gates.
- **Korean (한국어) UI.** Full interface localization — 1,931 strings; core terminology confirmed by a
  native Korean reviewer (a bounded glossary review, not of all strings); trust-critical strings
  byte-pinned like zh-CN; and explicit Hangul glyph-range
  registration guarded by a real-render regression test.
- **Fixed: startup crash with a VMware VM active** — windowed builds crashed writing the VMware
  USB-passthrough notice to a console stream that doesn't exist in windowed builds.
- **Fixed: Diagnostics tab selection silently reset to Status** on the next refresh (also the
  cause of the first-run "How to verify this" link landing on the wrong tab). Real tab selections
  are now recorded correctly, with a real-rendering regression test.

No new wrapper-written controller settings, no network, nothing uploaded.

## v2.6.1 — 2026-07-17

Honesty and robustness point release on top of v2.6.0.

- **Trust Matrix "Applied changes" is labeled as policy, not evidence.** The row previously showed a
  green "Verified by read-back" chip unconditionally; it now carries a muted "Verification policy"
  chip and states the real, narrow scope. Every write reports its outcome; the Restore, Safe Import
  and settled inline-deadzone flows run a final read-back comparison, and a profile Apply attempts
  read-back checks for step size and lighting zones only — successful writes to its other fields,
  including write-only ones, are reported as sent, not verified.
- **Scoped write-verification wording across the trust surfaces.** The first-connect trust card, the
  Diagnostics trust panel and the About disclaimer now name the specific read-back paths instead of
  implying every write is verified.
- **Simplified Chinese: localized support guides.** The Firmware and Windows Stack support guides now
  render in Chinese for zh-CN users.
- **HID robustness.** Hardened cancellation and recovery of in-flight controller reads so a cancelled
  or stranded read can never be mistaken for a completed one.
- **Build self-verification.** Release builds carry a recorded manifest of the exact sources scanned
  at build time, which the in-app Trust Self-Check compares against the shipped non-EXE payload
  files (the running EXE carries an external-verification pointer instead of a claim).

No new wrapper-written controller settings, no network, nothing uploaded.

## v2.6.0 — 2026-07-12

Trust + honesty release. New "What we know right now" provenance card (Diagnostics → Guidance)
shows verified-from-device / inferred / unknown per fact and updates live. Firmware and active
profile now populate from the official app's open window via UI Automation, labeled "Official App
UI" (never "Verified from device"); the right rail and Home show the source and keep a "(last
read)" qualifier until refreshed this connection. Firmware provenance is now labeled in
compatibility reports, share cards, and diagnostic bundles. The first-run notice is shorter and
states honestly that live controls write immediately, with a verify-before-accept link. Simplified
Chinese now localizes the Controller vibration/trigger/lighting choices. External and internal
adversarial reviews hardened the release: Safe Import creates its restore point before writing and aborts if it
can't; other device writes disclose a missing checkpoint; "Last applied" records the curve actually
sent when 8-point support can't be confirmed; the Trust Self-Check fails closed when its scan can't
run; and restore points, module records, and data migration are now crash-safe. No new
wrapper-written settings, no network, nothing uploaded.

## v2.5.0 — 2026-07-04

Feature release: a read-only model fingerprint (VID/PID, usage page, report shape, interface
inventory, SHA-256 digest — serial excluded, local-only, shared only via the manual
Compatibility Report) now shows in the Trust Self-Check and feeds a community model corpus;
Home gains a "First steps" guided card (live step completion, auto-collapse when done,
dismissal persists) scoped honestly to the connected device; share-safe exports additionally
escape angle brackets and backslashes; a native-speaker Chinese localization pass (35
unifications + new-surface polish); assorted hardening from an eight-lane pre-release review.
No new write paths; fingerprint and First-steps flows hardware-smoked before the cut. First
CI-built release with attested provenance.

## v2.4.1 — 2026-07-03

Fix release: locale-independent device recognition (a reviewer's screenshot exposed our
detection bug on non-English Windows — recognition now uses the SetupDi device API instead of
parsing localized system-tool text; regression-tested against RU/DE/zh configurations), plus an
honesty batch: disconnects now update every screen in place with retained values labeled
"(last read)" (cleared on device-identity change), the spurious post-unplug "Detected" line is
gone, partial reads report how many fields were skipped, the Compatibility Report's firmware
field falls back to the last-read value so post-unplug reports stay complete, and a Home
explainer text was corrected in both languages. No new write paths; recognition and disconnect flows hardware-smoked before the cut.


## v2.4.0 — 2026-07-02

Context release: a wide-window layout that keeps device / profile / trust state in view beside a
focused work column, a Home screen reorganized around orientation, and trust surfaces one click
from anywhere. Display/layout-only — no new wrapper-written settings, no network calls, nothing
uploaded; same test discipline (full suite green on Python 3.12 / DearPyGui 2.3.1, with the
real-window layout budget check now process-isolated for determinism).

- **Adaptive context rail.** On windows wider than ~1600px, Home / Controller / Diagnostics /
  Live Verify show a right-hand rail: device model, connection, firmware, active profile, pending
  changes, the trust posture line, and one-click Read / Health Check / Trust Self-Check. Narrow
  windows keep the single-column layout; the rail renders only where it fits.
- **Home dashboard.** Orientation card (read → verify → then decide about writes) + compact
  device & profile status + the trust front door + a state-aware next step; connected and
  no-controller branches each give honest guidance.
- **Trust front door.** The v2.3.0 verify-it-yourself surfaces are linked from Home, the
  Diagnostics status tab, and the rail; several trust texts were tightened so each claim states
  exactly its scope.
- **Live Verify wide workspace.** Larger canvas + proportionally scaled diagram on wide windows;
  behavior and honest labels unchanged (XInput output only).
- **Sticks-first tab order.** Controller opens on Sticks; order: Sticks, Buttons, Triggers,
  Vibration, Lighting, Motion, Profiles.
- **Windowed launch.** Starts as a normal centered window at the reference size (sizes down on
  small displays) instead of maximized.


## v2.3.0 — 2026-07-01

Verify-it-yourself release: the app now demonstrates its local / no-network / no-driver claims,
turns a run into a share-safe compatibility report, and exports a one-page evidence card. All
opt-in, local, display/export-only — no new wrapper-written settings, no network calls, nothing
uploaded; same test discipline (full suite green on Python 3.12 / DearPyGui 2.3.1).

- **Trust Self-Check.** A Diagnostics panel that backs the trust posture with evidence — a static
  no-networking-imports scan; confirmation of no driver / virtual device / background service; the
  local-data location — claim-bounded per build/session, with one-click "Copy self-check."
- **Compatibility Report.** Opt-in "Create Compatibility Report" → a share-safe, copy-pasteable
  packet aligned to the compatibility-report issue template, plus a maintained public
  `docs/compatibility-matrix.md`; carries a self-reported-evidence claim boundary (not vendor
  certification / tournament / anti-cheat).
- **Shareable evidence card.** A single self-contained HTML/Markdown page (trust posture +
  device/config + diagnostic-bundle privacy posture + claim boundary); screenshotable, offline,
  nothing uploaded.
- **Live model polish.** Tidied edge-lighting and labels on the Live Verify controller model;
  behavior unchanged (lights XInput output only).

## v2.2.0 — 2026-06-30

Visibility-and-sharing release: the live controller model is redrawn with Front/Back/Top views
and a click-to-inspect panel, and diagnostics bundles can now be previewed before sharing. No
new settings are written by the wrapper (the new surfaces are read-only displays plus a local
export preview); same test discipline (full suite green on Python 3.12 / DearPyGui 2.3.1).

- **Front / Back / Top controller views.** The Live Verify model is redrawn closer to the real
  ZD Ultimate Legend with smooth contours and three switchable views; live lights track XInput
  output, while source-only labels (paddles, claws) are marked as not-live.
- **Click the model to inspect a control.** Selecting a control on the model or in the list
  opens an inspector (identity, live output, cached binding) with an "Edit binding" link to the
  Buttons tab; clicking a back paddle selects the paddle, not the button it outputs.
- **On-device binding guide.** Step-by-step instructions for assigning/clearing paddles and
  switching onboard profiles on the controller, with a clear note that LegendCTL can set a
  paddle but can't read paddle bindings back from the device.
- **Preview a diagnostics bundle before sharing.** Export opens a preview of exactly what the
  archive contains and the privacy posture of each part; the scrubbed file is written locally
  and nothing is uploaded.
- **Safer shareable reports.** Diagnostic text is scrubbed of local paths and written so
  special characters can't reformat the report when pasted elsewhere; the open-folder action
  stays within a safe local target.

## v2.1.0 — 2026-06-28

Visibility-and-honesty release: the app now shows the controller's real button bindings and
lights up controls live, while saying plainly where it can't read the device. No new settings
are written by the wrapper (the new surfaces are read-only displays); same test discipline
(full suite green on Python 3.12 / DearPyGui 2.3.1).

- **See your real button bindings.** The Buttons tab reads and displays the controller's
  current per-button mapping and refreshes in place after an in-app remap.
- **Honest paddle + profile display.** Unreadable back paddles show "Not set in LegendCTL"
  (never a false "Unbound") with a note on what can and can't be read; on-device profile slots
  are labeled "Profile 1–4" since their names aren't readable over USB.
- **Back-paddle map.** A code-drawn diagram shows where each paddle (M1, M2, LM, RM, LK, RK)
  sits, lighting the selected paddle's spot; drawn from the official manual layout and labeled
  as a selection guide, not a device read.
- **Live controller visualizer.** Live Verify shows a code-drawn controller that lights up as
  you press buttons/triggers and tracks the sticks live, with an honest note that it reflects
  XInput output, not which physical control was pressed.
- **Clearer "Profile: Not verified" status.** A tooltip explains it's an informational
  active-slot indicator (settings unaffected) and how to confirm it.
- **Readable Device vs Profile.** Human labels ("8000 Hz", "Not inverted", "Linear") replace
  internal values, and the comparison defaults to showing only what changed.
- **Tidier Restore Points.** Routine per-session auto-captures collapse behind a count with a
  one-click "Show all"; nothing is deleted and every restore point stays restorable.
- **Honesty/reliability fixes.** The display never invents a button name for a mapping kind
  LegendCTL doesn't model.

## v2.0.3 — 2026-06-27

LegendCTL rebrand plus a multi-slot live tester and a lighting-apply reliability fix. No new
settings are written by the wrapper; same test discipline (full suite green on Python 3.12 /
DearPyGui 2.3.1).

- **New LegendCTL look.** The app accent is now the LegendCTL blue, the About screen shows a
  radar mark drawn from the live deadzone visual, and the in-app display name reads
  "LegendCTL" across the window title, status bar, About panel, and first-run dialog.
- **Live Verify finds the pad on any XInput slot.** The tester scans player slots 0–3,
  auto-selects the first connected pad and sticks to it, re-scans on disconnect, and adds an
  Auto / Player 1–4 override with a live "Active: Player N" readout — so the ZD pad is found
  even when it enumerates as player 2–4 on a multi-pad bench.
- **Per-zone lighting writes now attempt read-back verification.** The apply path writes each
  lighting zone, reads it back, and retries on a confirmed mismatch, fixing a silent-reject
  that could drop the right-zone color on a profile apply. (An unreadable read-back falls
  back to the write outcome.)
- **Packaging: winget manifest added** under `packaging/winget/` for Windows Package Manager
  submission.

## v2.0.2 — 2026-06-26

Read-only Live Verify widening. The live tester now works with any connected XInput
controller for sticks, buttons, triggers, and circularity, while all HID settings writes
remain hard-gated to the verified ZD Ultimate Legend allowlist. No new settings are
written by the wrapper; same test discipline (full suite green on Python 3.12 /
DearPyGui 2.3.1).

- **Live Verify now works on any XInput controller.** Non-ZD pads can use the read-only
  stick, circularity, button, and trigger tester without claiming settings support.
- **HID writes remain ZD-only.** The device capability map exposes write support only
  for the allowlisted ZD Ultimate Legend, and controller settings, profile apply,
  restore, and firmware-deadzone write paths refuse honestly on non-ZD devices.
- **The UI labels unverified controllers plainly.** Controller settings and the
  Live Verify deadzone card show read-only messaging instead of implying writable
  support on generic XInput hardware.

## v2.0.1 — 2026-06-24

Post-release bug-fix update. Four fixes found while smoke-testing v2.0.0 on hardware.
No change to the set of settings the wrapper writes; same test discipline (full suite
green on Python 3.12 / DearPyGui 2.3).

- **Profile delete now works reliably.** The delete-confirmation popup was built outside
  the modal-swap seam, so its Confirm button could be dead after a prior Save+Apply (a
  consequence of DearPyGui's modal-rendering law) and the profile was never deleted. The
  popup now routes through the seam, covered by a live-DearPyGui regression test.
- **Joystick step-size writes now attempt read-back verification.** Applying a profile
  that changes the step-size now writes, settles, reads back, and retries on a confirmed
  mismatch, reporting a real failure instead of silently leaving the device at its floor
  value. (An unreadable read-back falls back to the write outcome.)
- **The "Apply device settings?" confirmation now shows what it will write.** It lists
  the actual current → new device values (step size, polling rate), so applying a profile
  can no longer silently overwrite a step-size you just set; after a step-size change, a
  dismissible "Save to profile" prompt lets you persist it in one click.
- **Fixed a crash when dragging the Live Verify step-size slider.** The verified-write
  read-back could raise on real hardware (HID read timeout) and propagate to a crash; the
  verify path is now exception-safe and the live slider uses a plain write (verification
  stays on the deliberate Apply path).

## v2.0.0 — 2026-06-12

First feature-complete release of the wrapper. ~2,370 tests passing on Python 3.12 /
DearPyGui 2.3. Built as a PyInstaller portable folder + ZIP, with an optional Inno Setup
installer and published SHA-256 checksums.

### Controller settings

- Full settings surface on the controller's HID feature-report family, with read-back
  verification in the Restore, Safe Import, and inline-deadzone flows and the manual
  8000 Hz polling-rate confirmation (the write-only back-paddle bindings are reported as
  sent, not verified): USB polling rate (250–8000 Hz), 16×16 button bindings,
  deadzones, 3-anchor sensitivity curves plus 8-point curves (firmware v1.24+), axis
  inversion, joystick step-size, trigger range/mode/vibration, per-zone lighting,
  per-motor vibration, back-paddle bindings.
- Firmware write-quirk mitigations characterized on hardware and baked into the apply
  coordinator: per-field trailer writes, post-burst settles, deferred `step_size`,
  retry-once on first-read-after-burst timeouts.
- Wrapper profiles: save / apply / delete full controller state, with device-global
  fields (polling rate, step-size) confirmed separately before apply.

### Lifecycle & trust layer

- Restore Points: automatic capture before risky operations + manual capture; restore
  with per-entry read-back verification; retention pruning; per-row delete.
- Device vs Profile: read-only three-way diff (live device / selected profile /
  last-applied) with provenance-honest unreadable handling, 8-point encoding fold, and
  per-field drift highlighting backed by a persisted last-applied record.
- Health Report (guided measurement workflow, exportable Markdown/JSON) and 20-second
  Readiness Check sharing the same measurement primitives.
- Wear Ledger (append-only lifecycle log), Module Passport (per-side stick-module
  fingerprints + advisory trend analysis), Diagnostic Bundle (path-sanitized export).
- Trust card at first connect; full English + Simplified Chinese parity.

### Architecture & robustness

- Threaded HID-job seam: profile apply, restore, full reads, and import applies run off
  the render thread; every device-touching control refuses honestly while a job is in
  flight; UI stays live during multi-second device work.
- Deferred-UI / modal-swap seam encoding DearPyGui's empirically-benched modal law
  (a modal created in the same pass another modal was showing never renders; the seam
  paces teardown and create across rendered frames). Manual bench tool in `tools/`.
- Late-connect wiring fix (profile apply / restore points now work when the controller
  connects after launch), restore-point retention pruning wired on every capture,
  batch-read deadline budget, category-registry drift gates, atomic profile saves,
  honest "each write's outcome is reported; read-back verification runs in the
  Restore / Safe Import / inline-deadzone flows and the manual 8000 Hz polling
  confirmation; write-only fields are sent, not verified; never verified from a write
  outcome alone" semantics.

### Known residuals (tracked, none blocking normal use)

- Safe Import (profile sharing) is dev-gated and parked pending a maintainer decision.
- Device-vs-Profile last-applied column: logic is covered by the test suite; on-hardware
  verification is pending.
- Minor deferred polish: a few unused i18n keys, some event-log language mixing, and
  small UI tuning items.

### Historical

LegendCTL grew out of an earlier controller-input latency-analysis tool; that code is a
separate project and is not part of this repository (see "Historical: lineage" in the README).
Development tooling used to build the wrapper is kept separately and is not shipped here.
