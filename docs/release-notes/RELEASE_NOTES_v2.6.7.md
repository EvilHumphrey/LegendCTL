# LegendCTL v2.6.7

This release fixes cases where LegendCTL could overwrite a setting you didn't
change, settings that didn't stick after applying a profile, and a case where
the app could get stuck.

## Fixed

- **Settings that didn't stick after Apply.** The controller can ignore a
  setting that arrives too soon after the one before it. LegendCTL now leaves
  more time between settings when it applies a profile, restores a restore point,
  runs Safe Import, retries failed settings or sends live edits. Applying a full
  profile takes a few seconds longer.
- **USB polling rate.** The controller stores two more values right after the
  USB polling rate. They are most likely the 2.4G and Bluetooth rates, but that
  isn't confirmed. Changing the USB rate used to overwrite both. LegendCTL now
  sends back the two values it last read on the current connection. If it can't
  read them, it doesn't change the rate. If something else changed them while
  LegendCTL was connected, use Read before changing the rate.
- **Deadzones in Live Verify.** Moving one slider writes all four deadzone
  values. If the sliders were showing old values, for example after applying a
  profile, the other three were put back too. The sliders now follow each
  completed settings read and lock when it returns no deadzones, unless a slider
  edit is still being sent or checked.
- **Slider edits that arrived late.** A deadzone, step-size or polling-rate edit
  still waiting to be sent could land after a profile Apply, Restore or Safe
  Import and undo it. It is now dropped when the newer operation writes the same
  setting.
- **Stuck on "Controller operation still running".** If the controller stopped
  taking commands, the app could wait until it was unplugged. LegendCTL now
  limits how long it waits for a write. If it can't tell whether the write went
  through, it stops that operation and sends nothing more until a new session can
  start, with Read or by reconnecting the controller. Settings sent before that
  point may have been applied.
- **Old values after a read or import.** A read that fails or returns nothing no
  longer leaves older values on screen as if they were current. After a Safe
  Import, the next edit starts from what the controller reports, not from the
  values before the import.
- **Controller page edits.** Vibration, trigger, stick curve, axis and lighting
  edits are now included when you save the current settings as a profile. Before,
  the profile could keep the values from before the edit. If the last read didn't
  return vibration, a trigger, an axis or a lighting zone, LegendCTL asks you to
  read again instead of sending old values with your edit.
- **Saving during an Apply or import.** The current settings can't be saved as a
  profile until the operation finishes, so old values don't end up in it.
- **Back paddles after a Restore.** Bindings sent by a restore now replace the
  ones LegendCTL remembered, on screen and in saved profiles.
- **Checks with more than one controller.** Health Check, Readiness Check and
  Module checks now measure the controller slot chosen in Live Verify, and don't
  switch to another controller partway through. A Health Report takes the name,
  polling rate and profile from the connected ZD controller, so choose that
  controller's slot if more than one is connected.
- **Health Report.** The exported report now names the profile last applied to
  that controller, not the profile edited most recently. If some of that
  profile's settings failed, it doesn't name one.

## Changed

- When the controller doesn't answer at all, the app suggests checking its
  firmware. LegendCTL may not work with versions older than 1.18.
- Trust Self-Check describes its network result as what it is: a static scan
  that found no networking imports.
- Release builds now stop if a scan of the app's own source finds known
  input-injection calls or automation imports.
- Restore points, the last-applied record and module records now share the same
  save code.
- Unused code left over from earlier versions was removed, including the
  hidden-interface code that v2.6.6 had already disabled.

## What was tested

The polling-rate, deadzone, late-edit, Restore and setting-spacing fixes were
tried on one real controller with firmware 1.24. The write time limit was tested
on that controller by forcing it to expire; a controller that has actually
stopped responding was not available to test with. The other fixes are covered by
automated tests.

As before, a completed write means Windows accepted it, not that the controller
confirmed it. After Apply and Restore, LegendCTL reads the settings back and
lists anything that doesn't match or couldn't be read. When every write goes
through, Safe Import checks too: it names settings that didn't come back as
sent, or says how many couldn't be checked. If a write or the read-back itself
fails, it says so instead.
Back-paddle bindings can't be read back, so they are reported as sent, not
verified.

LegendCTL is a standalone, unofficial configurator for the ZD Ultimate Legend.
It runs locally, with no telemetry and no bundled drivers.
