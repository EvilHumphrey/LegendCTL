---
title: "ZD Ultimate Legend Deadzone & Circularity Guide"
description: "Tune ZD Ultimate Legend deadzones and view circularity with LegendCTL's standalone Windows tester and USB-HID settings workflow. No official ZD app required."
---

# ZD Ultimate Legend deadzone & circularity tuning guide

A practical guide to reducing unwanted stick input and measuring circularity on the ZD Ultimate Legend,
using [LegendCTL](https://github.com/EvilHumphrey/LegendCTL) — a free, open-source, fully-local Windows app that
configures the controller's settings over USB-HID. LegendCTL is **standalone** (no official ZD app required) and is
**not** a firmware updater.

**Quick answer:** You can *tune deadzones* (and sensitivity, step size, axis inversion) as onboard settings, and you
can *measure* each stick and its **circle** with a read-only check. Tuning deadzones changes settings;
the check only **shows** what the stick is doing — it doesn't alter the stick's physical/firmware behavior.

## Before changing settings: baseline and restore point

1. Plug the controller in over USB and open LegendCTL.
2. Open **Stick Check** and run it — about a minute. Save the result with a name for your stick module, so you
   can compare *after* you change something.
3. LegendCTL saves a **Restore Point** before every change, and you can save the settings as a **profile** on the
   Profiles page. Do that first, so you can always go back.

## What deadzones change on the ZD Ultimate Legend

A deadzone tells the controller to ignore part of the stick's travel:

- **Center (inner) deadzone** — an inactive zone near the resting position. Raise it to suppress small unwanted
  movement near center; raise it too far and small intentional movements get ignored.
- **Outer (peripheral) deadzone** — a saturated zone near maximum travel, so the stick reaches "full" before it
  physically bottoms out.

Both are on the Sticks page. Nothing is sent until you press **Apply**. LegendCTL then reports each write's outcome, and
reads every value it wrote back from the controller to compare it.

## How to read the circle in Stick Check

**Stick Check** draws the edge of each stick's travel and gives its **average circle error** — how far that edge is from
a perfect circle. **Live Input** shows both sticks moving, to try a change. A perfectly round trace is uncommon on *any* controller, and a stock
reading that isn't a perfect circle is usually a normal characteristic of the stick design, not a fault. Read it as a
*measurement to compare against*, not a pass/fail grade:

- Keep the stick pressed against its edge while you roll it. How hard you press changes the figure, and so does an outer
  deadzone.
- Use it to compare **before vs after** a change you make (a cap, a module reseat, a deadzone tweak).

## Using the read-only tester with other XInput controllers

Stick Check and Live Input read from XInput, so they are largely controller-agnostic — you can
use them with most XInput pads. The *settings* above (deadzone, sensitivity,
polling, etc.) are ZD-Ultimate-Legend-specific because they ride that controller's HID protocol; on a non-ZD pad
LegendCTL stays read-only and won't attempt any write.

## Avoid chasing phantom input with too much deadzone

If you see small unwanted movement ("phantom input") at rest, it's tempting to crank the center deadzone up. A little
can help, but a large center deadzone shrinks your usable precision near center and can mask — rather than address — a
hardware/calibration issue. If phantom input or drift persists after a modest deadzone, treat it as a calibration or
hardware question (see the [stick-swap calibration guide](zd-ultimate-legend-stick-swap-calibration.md)) rather than
piling on more deadzone.

## Step size, sensitivity curves, and axis inversion are separate settings

Deadzones are only one part of stick feel. LegendCTL also configures, as distinct settings:

- **Sensitivity curves** (3-point, plus 8-point on v1.24+ firmware) — how stick travel maps to output.
- **Step size** — the granularity of the response.
- **Axis inversion.**

Change one thing at a time and check again, so you know what each adjustment did.

## Troubleshooting off-center input, drift, and uneven circularity

- **Off-center at rest** → check the center deadzone, and confirm the stick is properly calibrated (calibration is
  separate from settings — see below).
- **Drift that grows or persists** → likely hardware/calibration, which is outside what settings can fix.
- **Uneven circularity** → this reflects the stick's physical/firmware behavior; the check helps you *see and compare*
  it, but LegendCTL doesn't change circularity directly.

## Limits

LegendCTL is **not** a firmware flasher, has **no macro editor, turbo or automation**, installs **no drivers or virtual
devices**, and makes **no network calls**. It configures supported settings and shows you the result — it doesn't
repair hardware or modify firmware.

## See also

- [Calibration after a stick-module swap](zd-ultimate-legend-stick-swap-calibration.md)
- [Official ZD app vs LegendCTL: which tool to use](official-zd-app-vs-legendctl.md)
- [FAQ](FAQ.md) — "does it have macros/turbo?", "can it fix drift?"
- [SmartScreen & SHA-256 verification](install-windows-and-smartscreen.md) — first-install trust checks
