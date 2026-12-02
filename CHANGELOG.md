# Changelog

Versions are `MAJOR.MINOR.PATCH.build`; the in-app release notes match the
`MAJOR.MINOR.PATCH` heading below.

## [0.7.0] — 2026-12-01

Logging, playback and a new graphing window.

### Added

- **One Logging window.** Tools > Logging can save a full copy of everything
  the truck sends, or just the live values you choose in a simple CSV file.
  The full copy can be played back later as if you were connected live.
- **Play saved logs.** File > Load Log File plays a saved log in real time.
  There are play, pause and stop buttons, a loop button, a close button, a
  timer, and a progress bar you can click or drag to jump around.
- **Record button.** The record button in the player stays white when idle
  and turns red while recording. Click it to open the Logging window.
- **Graphing window.** Tools > Graphing lets you tick live values and watch
  up to 10 colour-coded charts at once (two columns, five rows).
- **Clear logging choices.** Only values the truck is actually sending are
  listed, and each shows its current reading so you know it can be recorded.

### Improved

- The player remembers your graphs when you close its window; disconnecting
  clears them for the next truck.
- Starting a log re-reads the truck and module identity, so the log still
  contains it when you start logging mid-session.
- Full-truck logs go in a `captures` folder and CSV logs in a `logs` folder.
- The live graph shows the last 20 seconds and keeps scrolling.
- The live-data list no longer jumps back to the top when you pick a value
  to graph.
- The connection and error logs keep themselves small automatically.

## [0.6.0] — 2026-11-30

Off-highway identity and read-only diagnostics.

### Added

- Read-only J1939-73 diagnostics (DM4/5/6/8/10/12/19), with pending codes.
- UDS identification on the heavy-duty bus.
- Results-only RoutineControl requests.
- PIN database for off-highway equipment.
- Equipment identity from the PIN, the controllers, the NAME and the engine.
- Deere P-Tier and the main off-highway makes.
- 13-character and blank PINs; self-naming machines.
- Engine ratings from configuration data.
- On-board test listing: shows the tests the engine reports; nothing is started.
- More live data on J1939: EGR valve position, VGT actuator, turbo bypass,
  commanded rail pressure, desired throttle.
- More live data on the Cat Data Link: cylinder count, cylinder cutout
  status, engine oil temperature, injector actuation pressure, lamp status,
  lifetime counters.

### Fixed

- Trap-outlet temperature scaling.
- Data-link escape frames no longer decoded as values.
- DEF tank level and temperature byte order.
- Aftertreatment panel shows only reported values.

### Improved

- DEF concentration display.
- Module tooltip identity sheet.
- PDF report: pending codes, CAL ID/CVN.

## [0.5.0] — 2026-11-17

Heavy-duty identification and OEM fault-code coverage.

### Added

- VIN and PIN identification, fully offline.
- Truck and commercial VIN engine decoding for 2001 and newer.
- Fault-code cross-references (CAT CDL, Deutz, FPT, AGCO, Yanmar).
- Fault descriptions are code names; failure text keeps its own column.
- Eaton Endurant HD/XD and UltraShift PLUS / Fuller Advantage fault codes.
- More live data: ETC8, TFAC, ET3, TCW, EEC4, FD, ACC1, AT1AC1,
  AT2IMG/AT2OG2, TCO1.
- New J1587 decoders: accelerator position #2, parking brake switch.
- Offline OBD-II engine decoding from VIN position 8.

### Improved

- Context-aware VIN engine decoding; the exact VIN resolves the engine.
- Rated power and speed on the Engine line.

### Fixed

- J1587 PID 25 decodes as four 2-bit states.
- J1587 PID 40 retarder level is a 4-bit field.
- Bit-mapped PID decoding can no longer raise on an odd value.
- Bogus VINs no longer display.
