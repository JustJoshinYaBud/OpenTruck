# Changelog

Versions are `MAJOR.MINOR.PATCH.build`; the in-app release notes match the
`MAJOR.MINOR.PATCH` heading below.

## [0.7.0] — 2026-12-02

Everything since 0.5.0: off-highway identity, more diagnostics, logging, log
playback and graphing.

### Added

- **Logging window (Tools > Logging).** Save a full copy of the vehicle's
  data, or a CSV of just the live values you pick. Both can be played back
  later.
- **Play saved logs (File > Load Log File).** Replays a saved log in real
  time, with play, pause, stop, loop, a timer and a seek bar.
- **Record button.** Stays white when idle and turns red while recording.
  Click it to open the Logging window.
- **Graphing window (Tools > Graphing).** Graph up to 10 live values at once
  in colour-coded cards.
- Read-only standard fault and readiness messages, including pending codes.
- Part and serial numbers from more controllers on the heavy-duty bus.
- Off-highway PIN database, with equipment identity from the PIN, the
  controllers and the engine.
- John Deere P-Tier and the main off-highway makes.
- 13-character and blank PINs; machines that report only part of their
  identity still show what they know.
- Engine ratings from configuration data.
- More live data on J1939 and Cat machines, including EGR, turbo,
  fuel-pressure, oil-temperature and lamp values.

### Improved

- Graphs stay put when the window is closed and clear when you disconnect.
- Starting a log records the vehicle and module identity too.
- Full logs are saved in `captures/`, CSV logs in `logs/`.
- The live graph shows the last 20 seconds and keeps scrolling.
- The live-data list no longer jumps to the top when you pick a value.
- Log files are kept small automatically.
- Clearer DEF concentration display.
- Module tooltip identity sheet.
- PDF report includes pending codes and calibration IDs.

### Fixed

- Exhaust temperature scaling.
- Control messages no longer appear as live values.
- DEF level and temperature reading order.
- Aftertreatment panel shows only reported values.

### Build 0.7.0.251 — 2026-12-04

- A loading window while OpenTruck starts, and a visible update window
  while an update installs.
- More live data: exhaust pressure, estimated brake power, turbine outlet
  temperature, valve-actuation and EGR pressure, friction torque.
- Engine model shown from the vehicle identity tables (2024+ years fixed).
- Nine more Cummins fault codes named.
- Vehicle panel no longer clips long engine and software lines.

## [0.5.0] — 2026-11-17

Vehicle identification and broader fault-code coverage.

### Added

- VIN and PIN identification, fully offline.
- Engine decoding from the VIN for 2001 and newer trucks.
- More manufacturer fault-code names (Cat, Deutz, FPT, AGCO, Yanmar).
- Fault table shows the code name and the troubleshooting text in separate
  columns.
- Eaton transmission fault codes.
- More live data across engine and transmission controllers.
- More J1587 live data.
- Offline OBD-II engine decoding from the VIN.

### Improved

- VIN engine decoding picks the exact engine.
- Rated power and speed shown on the Engine line.

### Fixed

- J1587 switch and retarder values.
- Unusual J1587 values no longer cause an error.
- Bad VINs no longer display.
