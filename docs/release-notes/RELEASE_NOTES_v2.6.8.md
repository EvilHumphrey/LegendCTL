# LegendCTL v2.6.8

This release fixes six buttons that had each other's names, and stops LegendCTL
from replacing macros on ordinary buttons when it applies a profile.

## Check your profiles first

In v2.6.7 and earlier, six buttons had the wrong names:

| The app said | It was really |
| --- | --- |
| LT | Back |
| RT | Start |
| Back | LS |
| Start | RS |
| LS | LT |
| RS | RT |

So binding an extra button to LT made it press Back. The names are right now.

- **Extra buttons (M1–M4, LM, RM, LK, RK) in a saved profile are kept by name.**
  If you chose a button by trying it until it worked, the profile may now do
  something else. For a profile that may have the old names, LegendCTL says which
  extra buttons to check: Safe Import before you apply it, and Apply afterwards.
  It doesn't change the profile. Fix what's wrong and save the profile again.
- **Older restore points** get the names of what was really sent, so restoring
  one sends the same thing as before.
- The 16 ordinary buttons are kept by number. A saved profile still sends the
  same thing for them, and now shows its right name.

## Fixed

- **Macros, keyboard keys and button combos on ordinary buttons.** LegendCTL
  can't put these back, so Apply, Restore, Retry and Safe Import now look at each
  ordinary button before writing it. If it holds one of these, it's left as it
  is and the result names it. To replace it, set it in the Buttons tab.
- **Saved profiles and restore points with such a button.** A macro or keyboard
  key made a file LegendCTL couldn't open again, and a combo was saved as just one
  of its buttons. Now all three are left out, and saving a profile says which
  buttons that was. If nothing LegendCTL can restore could be read, it doesn't
  create a restore point.
- **Settings that couldn't be read back.** After an Apply, Restore or Safe
  Import, a button or light that didn't answer was reported as having a different
  value, though none was read. It now counts as not confirmed.
- **Results when nothing was written.** The compatibility report keeps the
  previous write result when an Apply, Retry or Safe Import leaves everything
  alone, or loses the controller before it tries its first setting. It also keeps
  it when a Safe Import only saves the profile, can't save it, or can't make its
  restore point.
- **The button editor** no longer fills in an action from before a refresh that
  couldn't read the button. If there's nothing to fill in, choose an action
  first.
- **Restore points with the same id.** Opening, deleting or cleaning up restore
  points passes over a file that can't be used but has the same id as one that
  can.

## What to know

- **Macros on the extra buttons aren't protected.** The Windows app doesn't read
  those buttons, so applying a profile that sets one still replaces whatever is
  on it.
- If an ordinary button can't be read, LegendCTL goes by what it last read there
  on this connection. With nothing to go by, it writes the button as before. It
  stops looking after two failed reads in a row or about three seconds, and the
  buttons after that are treated the same way.
- A profile or restore point that an earlier version saved with a macro or keyboard
  key on an ordinary button still doesn't open. If it saved a button combo, the
  file may open, but only one of the combo's buttons was saved. The other can't be
  recovered from the file.

## What was tested

On one real controller with firmware 1.24, a macro, a keyboard key and a button
combo were put on three ordinary buttons. Apply left all three in place and named
them. Retry and Restore left them in place too, each with the macro button among
the settings it was asked to change. A saved restore point left all three out and
opened again. The macro was an empty one, so this shows that the button was left
alone, not that a macro plays. Safe Import uses the same code to apply settings,
but wasn't tried with a macro on that controller. The other fixes are covered by
automated tests.

As before, a completed write means Windows accepted it, not that the controller
confirmed it. Extra-button bindings are reported as sent, not verified.

LegendCTL is a standalone, unofficial configurator for the ZD Ultimate Legend.
It runs locally, with no telemetry and no bundled drivers.
