# LegendCTL v2.6.7

This release fixes cases where LegendCTL could overwrite a setting you didn't
change, and a case where the app could get stuck.

## Fixed

- **USB polling rate.** The controller stores two more values right after the
  USB polling rate. They are most likely the 2.4G and Bluetooth rates, but that
  isn't confirmed. Changing the USB rate used to overwrite both. LegendCTL now
  reads them first and sends them back unchanged. If it can't read them, it
  sends nothing.
- **Deadzones in Live Verify.** Moving one slider writes all four deadzone
  values. If the sliders were showing old values, for example after applying a
  profile, the other three were put back too. The sliders now update after every
  read, and they lock when a read returns no deadzones.
- **Slider edits that arrived late.** A deadzone, step-size or polling-rate edit
  still waiting to be sent could land after a profile Apply, Restore or Safe
  Import and undo it. It is now dropped when the newer operation writes the same
  setting.
- **Stuck on "Controller operation still running".** If the controller stopped
  taking commands, the app could wait until it was unplugged. Each write now has
  a time limit. When it passes, the app says the controller stopped responding
  and sends nothing more until you reconnect it. Settings sent before that point
  may have been applied, and the message says so.
- **Empty reads.** A read that returns nothing now counts as failed, and older
  values are no longer shown as current.
- **Saving.** Restore points, the last-applied record and module records are now
  saved in one step, so an interrupted save can't leave half a file.
- **Checks with more than one controller.** Health Check, Readiness Check and
  Module checks now use the controller slot chosen in Live Verify, and don't
  switch to another controller partway through.
- **Health Report.** The exported report now names the profile last applied to
  that controller, not the profile edited most recently.

## Changed

- When the controller doesn't answer at all, the app suggests checking its
  firmware. LegendCTL may not work with versions older than 1.18.
- Trust Self-Check describes its network result as what it is: a static scan
  that found no networking imports.
- Release builds now stop if the shipped code contains known input-injection
  calls.
- Unused code left over from earlier versions was removed, including the
  hidden-interface code that v2.6.6 had already disabled.

## What was tested

The polling-rate, deadzone, late-edit and Restore fixes were tried on a real
controller with firmware 1.24. The write time limit was tested on that
controller by forcing it to expire; a controller that has actually stopped
responding was not available to test with.

As before, a completed write means Windows accepted it, not that the controller
confirmed it. Apply, Restore and Safe Import read back every readable value they
write and list anything that doesn't match. Back-paddle bindings can't be read
back, so they are reported as sent, not verified.

LegendCTL is a standalone, unofficial configurator for the ZD Ultimate Legend.
It runs locally, with no telemetry and no bundled drivers.
