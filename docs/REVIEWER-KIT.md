# LegendCTL — Reviewer / Tester Kit

A one-stop kit for anyone evaluating, testing, or writing about LegendCTL. The
ask is simple: **try it honestly and say what you actually find** — a candid
take is far more useful than a kind one. Everything below is fair game to quote,
screenshot, or record (MIT-licensed).

## What it is, in one line

A free, open-source, fully-local Windows configurator for the **ZD Ultimate
Legend** controller — open, auditable, and no-telemetry, for the settings it
supports. It runs standalone — the official ZD app isn't required.

## The 30-second pitch

LegendCTL reads and writes ZD Ultimate Legend controller settings (deadzones,
sensitivity curves, polling rate, buttons, extra buttons, triggers, lights, rumble)
on all four of its profiles over standard USB-HID. What makes it worth a look isn't any single
feature — gamepad testers and config apps exist — it's the **posture**:

- **Open source (MIT)** — every line is on GitHub; build it yourself.
- **Fully local** — the process makes zero network calls (no telemetry, no
  analytics, no auto-update). You can prove it in two minutes (below).
- **Honest writes** — it reports the real outcome of each write, and reads every
  readable value back to compare it.
- **Standalone** — talks straight to the controller; the official ZD app isn't
  required.
- **A safety net** — a Restore Point before every change, a local record of what the
  app did, and a clear Recovery path.
- **Honest about its limits** — bench-tested on a single unit; it says so, and it
  says when a value couldn't be read back.

It is **not** a macro editor or turbo tool, not a virtual-controller driver, and not a
firmware updater — those are deliberately absent.

## Get it (≈2 minutes)

Portable ZIP is the low-friction path — no admin, no installer:

1. Download `ZDUltimateLegend-v<version>-windows.zip` from the
   [latest release](https://github.com/EvilHumphrey/LegendCTL/releases/latest).
2. The build is currently **unsigned**, so Windows SmartScreen may show
   "Windows protected your PC" on first run. That can happen for unsigned or
   low-reputation downloads. Check the **SHA-256** against `SHA256SUMS.txt` to
   detect a mismatch or corruption, and use the GitHub attestation for the
   separate build-origin check. A same-channel hash does not authenticate the
   publisher; choose **More info → Run anyway** only if you independently trust
   the source and accept the unsigned-build risk.
3. Extract anywhere and run `ZD Ultimate Legend.exe` (the window/exe still carry
   the project's legacy name — same program).

You'll need a ZD Ultimate Legend plugged in via USB to exercise the device
features. Without one you can still look around.

## A suggested 5-minute test path

1. **Plug in & connect.** The app reads the profile the controller is using. The
   Profiles page shows all four, the same ones the ZD app has.
2. **Stick Check.** Open it and follow the five short steps. It
   measures jitter at rest, where each stick stops, the circle and the triggers, and
   you can save the result with a name for your stick module.
3. **Change a setting and apply it.** Move a few things, on any page. Nothing is sent
   until you press **Apply** — then it reports what happened with each setting and
   reads it back from the controller.
4. **See the safety net.** Open **Backups** — there's a Restore Point from before
   your change. Restore it to go back.
5. **Prove "no network" (the fun part).** Two ways now: open the in-app **Trust
   Self-Check** (Diagnostics) — it scans the *running* build for networking code,
   confirms no driver / virtual device / background service, and copies the result
   out; and/or follow [docs/verifying-no-network.md](verifying-no-network.md) to
   watch Resource Monitor show zero connections while the app runs and writes.
6. **Create a Compatibility Report + evidence card.** From
   Diagnostics, generate a share-safe **Compatibility Report** (your variant /
   firmware + what you actually tested) — it aligns to the public
   [compatibility matrix](compatibility-matrix.md) — and export the one-page
   **evidence card** (HTML or Markdown) summarizing the trust posture + your config.
   Both are pasteable / screenshotable and fully offline — handy if you're writing
   it up.

## What's genuinely differentiated (and what isn't)

- **Commodity:** a stick/circularity *tester*. Plenty of free web tools do that.
  Stick Check adds jitter, where the stick stops, and a history per stick module, but
  it's not the main reason to pick LegendCTL.
- **Differentiated:** an **open, local, no-telemetry, auditable** configurator
  that **reports each write's outcome and reads the values back** — and is **honest
  about untested hardware**.

For context (a category pattern, not a swipe at any one app): closed controller
and peripheral software commonly bundles telemetry and analytics SDKs.
LegendCTL's pitch is the inverse, and it's verifiable rather than asserted.

## Honest caveats (please mention these)

- **One unit, bench-tested.** Developed/verified on a single ZD Ultimate Legend
  (firmware v1.18 incl. 8K, v1.24 incl. 8-point sensitivity). The controller ships
  in six variants; other variants/firmware are best-effort — see the
  [compatibility matrix](compatibility-matrix.md) for the current evidence ledger.
- **Unsigned** today (a SmartScreen warning may appear; signing is planned via the
  SignPath Foundation OSS program once eligible).
- **AI-assisted**, human-directed and reviewed — disclosed in the
  [Acknowledgments](https://github.com/EvilHumphrey/LegendCTL/blob/main/README.md#acknowledgments); the code is open and
  test-enforced so the claims are checkable.
- **Solo, best-effort hobby project** — no support contract; see
  [SUPPORT.md](https://github.com/EvilHumphrey/LegendCTL/blob/main/.github/SUPPORT.md).

## Assets

- **Screenshots** (v3.0.0):
  - Sticks — ![Sticks](media/v300-sticks-dark.png)
  - Profiles — ![Profiles](media/v300-profiles-light.png)
  - Buttons and extra buttons — ![Buttons](media/v300-buttons-dark.png)
  - Stick Check — ![Stick Check](media/v300-stick-check.png)
- Need a specific shot, a higher-res capture, or a short
  clip of a particular flow? Open a Discussion and it's easy to provide.

## What feedback is most useful

Candid, not flattering. Especially: did the **download → SmartScreen → first run**
path feel safe and clear? Did writes behave as reported on your unit? Anything
confusing in the first 60 seconds? Anything that felt untrustworthy? Bugs and
"this didn't work on my controller" reports are genuinely welcome —
[file them here](https://github.com/EvilHumphrey/LegendCTL/issues/new/choose).

## Coverage notes

No endorsement is requested or implied — please test independently and say what
you find. If you do cover it, a link to the repo
(`https://github.com/EvilHumphrey/LegendCTL`) is appreciated so people can read
the source and verify the claims themselves. Everything here is MIT-licensed and
free to use.
