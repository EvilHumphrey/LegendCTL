# LegendCTL v3.0.2

A new app around the same controller settings: it looks like the web version now,
works with all four profiles on the controller, and sends nothing until you press
Apply. v3.0.0 and v3.0.1 builds were prepared but never published.

## New

- **A new look, dark or light.** Every setting is on one of a few pages, with a picture
  of your controller on top. The switch for dark and light is in the top corner. Until
  you use it, LegendCTL follows Windows.
- **All four profiles on the controller.** Look at any of them, change it, or switch the
  controller to it. They're the same four the ZD app shows, so a change you apply here
  is there too.
- **The extra buttons (M1–M4, LM, RM, LK, RK) show what they're set to.** Before, the
  Windows app could only set them. Macros and keyboard keys made in the ZD app are shown
  in words, and kept in saved profiles and restore points. LegendCTL asks before it
  replaces one. It still can't make macros.
- **One Apply button.** Change as much as you like on any page, then send it all
  together. LegendCTL saves a restore point first, sends only what you changed, and
  reads it back. If another app changed one of those settings in the meantime, it
  stops and shows you instead.
- **Stick Check.** About a minute for both sticks and triggers: how much a stick
  trembles at rest, where it stops when you let go, its circle, and how far the triggers
  travel. Save the result with the stick module that's in there and compare it later. It
  works with other XInput controllers too.
- **Live Input** shows the sticks, triggers and buttons as Windows gets them, to try a
  change.
- **Controller Guide** lists the shortcuts that work on the controller itself.
- **Import** is on the Profiles page. It shows what's in a file before anything is sent.

## Changed

- **Loading a saved profile only fills in the pages.** Look it over, then press Apply.
  It replaces changes you hadn't applied.
- Only one copy of LegendCTL runs at a time. Starting it again brings it to the front.
- The firmware version and the profile in use come from the controller.
- With two controllers plugged in, LegendCTL only connects to the one it shows.
- Results say more plainly what was sent, what came back different, and what couldn't be
  read.

## Gone

These pages were taken out, because the new ones do their job or because they said
more than they could know:

- Home, Controller, Device vs Profile, and the old Buttons, Sticks and Triggers pages
- Live Verify, replaced by Live Input and Stick Check
- Health Report, Readiness Check and Modules, replaced by Stick Check. Modules you
  named are still there, with their notes, and so are their old test results
- The Wear Ledger page and the Developer tab
- The "Controller verified" card that came up after every start

Your saved profiles and restore points still work, and the files of the old pages stay on
your PC.

## Web version

[Open it in Chrome or Edge](https://evilhumphrey.github.io/LegendCTL/app/).

- Dark and light, with the same switch.
- If the controller is unplugged, or you load a profile over changes you hadn't applied,
  those changes are set aside and you can bring them back.
- The picture of the controller is rounder and closer to the real one.
- **The press and gap times of extra buttons are gone.** They were new in the last
  version, and trying them by hand on a real controller showed that they do nothing: a
  normal extra button is pressed for as long as you hold it. They only count in macros.

## What to know

- A macro or keyboard key on one of the 16 *front* buttons stays on the controller, but
  saved profiles and restore points leave it out, because LegendCTL can't put it back.
- Motion controls, turbo and the sleep timer are set in the ZD app.
- Use LegendCTL and the ZD app one at a time. Both change the same controller.
- If a profile was saved before v2.6.8, LegendCTL may say which extra buttons to check.
  See the [v2.6.8 notes](RELEASE_NOTES_v2.6.8.md).

## What was tested

On one real ZD Ultimate Legend with firmware 1.24:

- The app's own pages and Apply button changed 21 settings of every kind at once in one
  profile, and all of them read back as set. The other three profiles didn't change.
  Replacing a macro, two restores, a change from another app, and switching profiles
  were tried too. At the end, all four profiles matched the copy from before.
- All eight extra buttons were pressed by hand, each set to something else, and each
  gave the right button. So did macros on six of them: played once, only while held, and
  repeating.

Other controllers and older firmware weren't tried. The rest is covered by automated
tests.

As before, a completed write means Windows accepted it, not that the controller
confirmed it. That's why Apply, Restore and Import read the values back.

LegendCTL is a standalone, unofficial configurator for the ZD Ultimate Legend.
It runs locally, with no telemetry and no bundled drivers.
