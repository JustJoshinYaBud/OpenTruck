# OpenTruck

[![Release](https://img.shields.io/github/v/release/JustJoshinYaBud/OpenTruck?label=release)](https://github.com/JustJoshinYaBud/OpenTruck/releases/latest)
[![Downloads](https://img.shields.io/github/downloads/JustJoshinYaBud/OpenTruck/total)](https://github.com/JustJoshinYaBud/OpenTruck/releases)
![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D4)
![Licence](https://img.shields.io/badge/licence-GPL--3.0--or--later-3da639)

**OpenTruck is a free diagnostic tool for trucks and heavy equipment.** It
plugs into the truck's diagnostic port through an RP1210 adapter (the same
kind of box diesel shops use) and tells you what the computers on the vehicle
are saying — in plain English, not dealer-tool prices.

![OpenTruck replaying a saved log with vehicle identity, fault codes and live data](docs/screenshots-main.png)

*Replay a saved log in real time. OpenTruck plays a recorded test drive back
as if the truck were still connected — every module, fault code and live
value updates exactly as it did on the road, with no vehicle or adapter
needed. Handy for reviewing a test drive from the desk.*

![Live graphing window with ten parameter charts](docs/screenshots-graphing.png)

*Tools ▸ Graphing — pick up to ten live values and watch them side by
side. Works during playback too.*

## Who is this software for?
The goal of this software is to be universal. It is meant to serve as a tool,
so anybody who owns their equipment can connect, view live data and codes, 
for free. It is a work in progress, so please double check any information 
the software gives you. It is designed to communicate with every type of 
equipment in north america that speaks the standard protocols, including 
medium duty pickup trucks over OBD-II. Will also talk to John Deere over 
a regular RP1210 adapter.

## What it is not
This is not a fully bidirectional program that's meant to replace paid 
service tools. It is simply to provide information for owners, mechanics,
operators, and clear codes so they can repair their equipment themselves.

## What it does

- **Speaks all four diagnostic protocols** — J1939 (2003+ trucks),
  J1708/J1587 (older trucks), **OBD-II** (2008+ cars and light/medium pickups)
  on the 16-pin port, and **CDL** on CAT-family
  adapters. OpenTruck auto-detects which ones the vehicle speaks when you
  connect.
- Works with trucks, tractors, and off-highway machines.
- **Shows every computer on the vehicle** — engine, transmission, ABS/brakes,
  and more — identified by name.
- **Reads fault codes** (check-engine / ABS trouble codes) from every module,
  with the code number, the description, and whether it's active right now or
  stored from before.
- **Clears fault codes** after the repair, the standard SAE way.
- **Live data** — coolant temp, oil pressure, RPM, speeds, air pressures, DPF
  status, DEF level, and dozens more, updating in real time, with a graph for
  any reading you click.
- **Warns you about dash lamps** — shows MIL / STOP / ABS / trailer-ABS lamp
  status straight from the bus, so you know what the driver is seeing.
- **Prints a PDF report** of the vehicle info, engine totals, and fault codes
  — good for keeping with the repair order.
- **Works with consumer OBD-II cables too** — an ELM327-class serial adapter
  covers 2008+ cars and light pickups; the Connect window lists every serial
  port present, identifies the adapter and finds its baud rate automatically.
- **Identifies the vehicle** — the VIN gives make/model/year, the
  engine (displacement, cylinders, fuel, maker's engine code), and each
  module's serial/part number where it reports one.
- **Logs data to a spreadsheet (CSV)** while the truck is running, for
  troubleshooting intermittent problems.


## What you need

- A Windows 10/11 PC
- An **RP1210 adapter** — the industry-standard diagnostic interface used by
  heavy-duty scan tools. OpenTruck lists any RP1210 adapter whose driver is
  installed on the PC and handles 32-bit-only drivers automatically. Adapters
  come from the installed driver, not from plugging the USB cable in — an
  adapter with no driver shows no entry, and the Connect window now explains
  which of the two is missing. OEM-branded versions work the same way: the
  John Deere USB-Link 3 is Nexiq USB-Link 3 hardware and appears under the
  Nexiq driver name, and the John Deere EDL3 appears under its own driver.
  **Fair warning:** not every adapter brand has been tested, so we can't
  guarantee that every RP1210 adapter will work. If yours doesn't, please
  open an issue so the list of known-good adapters can grow.
- **or** a consumer **ELM327-class OBD-II adapter** (USB serial) if you work on
  2008+ cars and light pickups rather than heavy trucks. No driver setup is
  needed — the Connect window lists every serial port the PC has, identifies
  the adapter and finds its baud rate. Unbranded clones work too.
- The vehicle, with the key ON (engine running for live data).
- **Caterpillar Comm Adapter 3 users:** its USB driver dates from 2016, and
  Windows 11's *Memory Integrity* (Core Isolation) setting can silently
  refuse to load it — the adapter won't connect on a stock Windows 11 24H2
  PC until that setting is turned off (or a newer CA3 driver is installed).
  OpenTruck detects the block and tells you exactly which setting to change.

## Getting started

1. **Install:** download `OpenTruckSetup-<version>.exe` from the
   [Releases](https://github.com/JustJoshinYaBud/OpenTruck/releases) page and
   run it. No Python or anything else needed — everything is included.
   (Windows may show a "Windows protected your PC" warning; click
   **More info → Run anyway**.)
2. **Connect the adapter** to the truck's diagnostic port and to the PC
   (USB), then turn the key ON.
3. **Open OpenTruck.** A short first-time setup appears (just once): pick your
   adapter so it's pre-selected for next time, choose where logs are saved —
   or skip it. Then click **Connect**, pick your adapter from the list, and
   click Connect.
4. **Click a module** on the left (Engine, Brakes, …) to see its details.
   Fault codes from *all* modules are listed together in the Fault Codes
   table — active codes first.
5. **Click any row in the Live Data table** to graph it.
6. When you're done: **Clear Fault** erases codes from the selected module,
   **Clear All Faults** erases them everywhere. The engine must be OFF to
   clear.

## Settings worth knowing

- **File ▸ Preferences…** — switch between **Canadian** (the default), **Metric**
  or **US Standard** units, choose where log files are saved, and set the
  connection and update options.
- **File ▸ Load Log File…** — replay a saved log or CSV as if you were
  connected to the truck.
- **Tools ▸ Logging…** — record the live values you choose to a CSV, or
  record the full bus for playback later.
- **Tools ▸ Graphing…** — chart up to 10 live values at once.
- **Tools ▸ Totals and Counters / Aftertreatment / ABS…** — trip totals,
  DPF/DEF detail and brake system views.
- **Tools ▸ Generate Report…** — save a PDF snapshot of the vehicle and its
  codes for the service file.
- **Developer ▸ Check Adapter…** — test each protocol the adapter offers and
  report what it receives.
- **Help ▸ Error logs** — connection and adapter errors, ready to copy into
  a bug report.
- **Help ▸ Check for Updates** — or just wait: OpenTruck checks by itself on
  startup. When a new version is out, you can let it **download and install
  the update for you** (with a progress bar) — OpenTruck closes, updates, and
  starts again by itself. Your settings and log files are kept.
- **If Windows blocks an automatic update**, the installer was stopped by
  SmartScreen or by Smart App Control before it could run. OpenTruck verifies
  the download and, when Smart App Control is enforced, warns you before
  closing so the program does not just disappear. In that case use **Open
  Download Page** and run the installer manually. Windows may also show an
  "unrecognized app" prompt on a PC that has not seen OpenTruck before; every
  release can be verified against the published SHA-256 checksum.

## Privacy

OpenTruck has no telemetry, analytics, or tracking. Its only network activity
is an update check against the **public GitHub Releases API** for this project
(silent on startup, or via **Help ▸ Check for Updates**), which sends no
personal data.

> **Windows Smart App Control / SmartScreen.** Windows may block or warn about
> an app it has not seen before. If Smart App Control blocks the installer,
> temporarily turn it off (Windows Security ▸ **App & browser control** ▸
> Smart App Control), install, then turn it back on; for SmartScreen, click
> **More info → Run anyway**. You can verify any release against the published
> SHA-256 checksum. Only disable these protections to run software you trust.

## If it won't connect

- **Check the adapter is listed.** If it is missing, its driver is not
  installed or the cable is not plugged in. Adapters marked *(32-bit driver)*
  work through a bundled helper.
- **Send in the log.** **Help ▸ Error logs** shows the adapter, the bus
  settings tried and the adapter's own error. **Copy all to clipboard** and
  paste it into an email.
- **Run Check Adapter.** **Developer ▸ Check Adapter** (vehicle plugged in,
  OpenTruck disconnected) tests each protocol and reports which ones receive
  data - a rate or wiring problem, the wrong data link, or another program
  holding the adapter.
- **Connected but no data?** Try **File ▸ Preferences ▸ Connection ▸ Open
  only one connection at a time**, then reconnect.
- **Two different failures.** "No data received" means the adapter connected
  but the vehicle said nothing - ignition off, wrong socket, or another bus.
  "No adapter is connected" means the cable could not be opened - a driver,
  port or device-in-use problem.

## License

OpenTruck is free software: you can redistribute it and/or modify it under
the terms of the [GNU General Public License, version 3 or (at your option)
any later version](LICENSE) (GPL-3.0-or-later). It is distributed in the
hope that it will be useful, but WITHOUT ANY WARRANTY; without even the
implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
See the [LICENSE](LICENSE) file for the full terms.

OpenTruck has no affiliation with, sponsorship from, or endorsement by any
vehicle, engine, or component manufacturer; all brand names are the property
of their respective owners. The diagnostic identifier tables are a
compilation assembled from sources found through ordinary internet search
and may be inaccurate, incomplete, or out of date.
