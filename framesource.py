"""OpenTruck - frame sources.

A `FrameSource` yields J1939 `Frame` objects. The replay source lets you test
all the parsing logic with zero hardware; the RP1210 source is the live
heavy-duty adapter backend.
"""
from __future__ import annotations

import connectlog

import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from modules.cdl import CDLMessage, format_wire
from modules.j1708 import J1708Message, parse_params
from modules.j1939 import Frame


class FrameSource(ABC):
    @abstractmethod
    def connect(self) -> None: ...

    @abstractmethod
    def read_frame(self) -> Optional[Frame]:
        """Return the next frame, or None if none is currently available."""

    @abstractmethod
    def write_frame(self, frame: Frame) -> None:
        """Transmit a frame (used for requests / DTC clear)."""

    @abstractmethod
    def close(self) -> None: ...


class LoggingSource(FrameSource):
    """Wraps a source and tees every frame (received AND transmitted) to a
    replay-format log with an `RX` / `TX` direction marker.

    Useful for capturing a real truck's traffic so it can be replayed or
    analysed offline (to add new live-data decoders / manufacturer codes,
    or to see exactly what request/clear frames the tool itself sent).

    Construct with a `path` to always log, or with no path and call
    `start(path)` / `stop()` later to toggle logging on demand (used by the
    GUI "Tools > Start Logging..." toggle and "Developer > Capture"). A lock
    keeps the GUI-thread start/stop safe against the reader thread's write.
    """

    def __init__(self, inner: "FrameSource", path: Optional[str] = None) -> None:
        self._inner = inner
        self._fh = None
        self._path: Optional[str] = None
        self._t0 = 0.0          # monotonic start of the current log file
        self._lock = threading.Lock()
        if path is not None:
            self.start(path)

    @property
    def logging(self) -> bool:
        return self._fh is not None

    @property
    def path(self) -> Optional[str]:
        return self._path

    def start(self, path: str) -> None:
        """Open a log file and begin teeing frames to it."""
        with self._lock:
            self._close_locked()
            self._fh = open(path, "w", encoding="utf-8")
            self._fh.write("# OpenTruck raw capture v2 "
                           "(RX = received, TX = transmitted)\n")
            self._fh.write("# Line: <direction> <elapsed_ms> <message>\n")
            self._fh.write("# (captures written before v2 have no "
                           "elapsed_ms column)\n")
            self._fh.write("# J1939 frame:   <arbid_hex>:<data_hex>\n")
            self._fh.write("# J1708 message: J1708 <mid_hex>:<pid_and_data_hex>\n")
            self._fh.write("# CDL message:   CDL <mid_hex>:<dest_iid_and_data_hex>\n")
            self._fh.write("# raw CAN frame: can2 <can_id_hex>:<data_hex>\n")
            self._fh.flush()
            self._t0 = time.monotonic()
            self._path = path

    def _log(self, direction: str, frame: Frame) -> None:
        """Append one frame to the log with its direction, flushing immediately
        so a still-running capture is readable on disk."""
        self._log_line(f"{direction} {frame.to_log_line()}")

    def _log_line(self, line: str) -> None:
        """Append one already-formatted line (the single write path, so the
        J1939, J1708 and CDL tees all flush the same way).

        The line arrives as ``<direction> <message>``; the elapsed time since
        the log was opened is inserted between the two, because a capture
        without timing can only be replayed as fast as the disk delivers it.
        """
        with self._lock:
            if self._fh is not None:
                try:
                    head, sep, tail = line.partition(" ")
                    ms = int((time.monotonic() - self._t0) * 1000)
                    stamped = "%s %d" % (head, ms)
                    if sep:
                        stamped += sep + tail
                    self._fh.write(stamped + "\n")
                    self._fh.flush()
                except Exception:             # noqa: BLE001
                    pass

    def stop(self) -> None:
        """Flush and close the log file, if any."""
        with self._lock:
            self._close_locked()
            self._path = None
            self._t0 = 0.0

    def _close_locked(self) -> None:
        if self._fh is not None:
            try:
                self._fh.flush()
            except Exception:                 # noqa: BLE001
                pass
            try:
                self._fh.close()
            except Exception:                 # noqa: BLE001
                pass
            self._fh = None

    def connect(self) -> None:
        self._inner.connect()

    def read_frame(self) -> Optional[Frame]:
        f = self._inner.read_frame()
        if f is not None:
            self._log("RX", f)
        return f

    def write_frame(self, frame: Frame) -> None:
        # Record outgoing traffic too (request / clear frames the tool itself
        # transmits), tagged TX so analysis can separate the two directions.
        self._log("TX", frame)
        self._inner.write_frame(frame)

    def send_j1708(self, mid: int, data: bytes) -> None:
        """Log and forward an outgoing J1708/J1587 transmit."""
        self._log_line(f"TX J1708 {mid:02X}:{data.hex().upper()}")
        inner = getattr(self._inner, "send_j1708", None)
        if inner is not None:
            inner(mid, data)

    def send_cdl(self, data: bytes) -> Optional[int]:
        """Log and forward an outgoing CDL transmit.

        The Cat Data Link is request/response: without the transmit side in
        the capture, a CDL exchange cannot be read back at all (every reply
        arrives against a request that isn't in the file). Forwarding still
        happens when logging is off - the log is a tee, never a gate.
        """
        self._log_line("TX " + format_wire(data))
        inner = getattr(self._inner, "send_cdl", None)
        if inner is None:
            return None
        return inner(data)

    def close(self) -> None:
        self.stop()
        self._inner.close()


class ReplaySource(FrameSource):
    """Replays frames from a text log.

    Log format, one frame per line:
        <arbid_hex>:<data_hex>
    e.g.  18FECA00:FC003A0000000000
    Blank lines and lines starting with '#' are ignored.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._frames: list[Frame] = []
        self._i = 0

    def connect(self) -> None:
        self._frames = []
        with open(self.path, "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if not parts or parts[0].startswith("#"):
                    continue
                # Trim an optional direction prefix ("RX" / "TX") and the
                # elapsed-ms column the v2 capture format writes between the
                # direction and the message; older logs carry neither.
                if parts[0] in ("RX", "TX"):
                    parts = parts[1:]
                if len(parts) > 1 and parts[0].isdigit():
                    parts = parts[1:]
                if not parts:
                    continue
                arbid_s, _, data_s = parts[0].partition(":")
                try:
                    self._frames.append(
                        Frame.from_arbid(int(arbid_s, 16), bytes.fromhex(data_s)))
                except ValueError:
                    continue
        self._i = 0

    def read_frame(self) -> Optional[Frame]:
        if self._i >= len(self._frames):
            return None
        f = self._frames[self._i]
        self._i += 1
        return f

    def write_frame(self, frame: Frame) -> None:
        # read-only replay: ignore writes
        pass

    def close(self) -> None:
        pass


class CdlReplaySource(FrameSource):
    """Replays the Cat Data Link lines of a capture (``RX/TX CDL <mid>:<rest>``).

    A capture holds several buses and ``ReplaySource`` only understands the
    J1939 lines, so replaying a CAT machine in the app used to show the J1939
    half and none of the CDL live data - on the 2026-11-19 938H loader that
    meant engine speed and nothing else, the very dead end the capture was
    meant to reproduce. This source hands the CDL half to CdlSession in file
    order, transmit lines included, so the request/response gate behaves
    exactly as it does live.

    Only the formatted shape is replayed (``CDL <mid>:<dest+iid+data>``, what
    LoggingSource writes). Older captures carrying the undecoded raw-buffer
    shape (``cdl <hex>``) are skipped rather than guessed at.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._frames: list = []
        self._i = 0

    def connect(self) -> None:
        from modules.cdl import CDLMessage

        self._frames = []
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                # Optional direction and v2 elapsed-ms column before the tag.
                if parts and parts[0] in ("RX", "TX"):
                    parts = parts[1:]
                if len(parts) > 1 and parts[0].isdigit():
                    parts = parts[1:]
                if len(parts) < 2 or parts[0] != "CDL":
                    continue
                mid_s, _, rest = parts[1].partition(":")
                try:
                    mid = int(mid_s, 16)
                    raw = bytes.fromhex(rest)
                except ValueError:
                    continue
                if not raw:
                    continue
                self._frames.append(CDLMessage(
                    mid=mid, dest=raw[0], iid=raw[1], data=raw[2:],
                    raw=bytes([mid]) + bytes(raw)))
        self._i = 0

    @property
    def frame_count(self) -> int:
        return len(self._frames)

    def read_frame(self):
        if self._i >= len(self._frames):
            return None
        f = self._frames[self._i]
        self._i += 1
        return f

    def write_frame(self, frame) -> None:
        pass                                 # read-only replay

    def close(self) -> None:
        pass


@dataclass
class TaggedFrame:
    """A received frame tagged with the protocol it arrived on, so a
    multi-protocol reader can route it to the right decoder (J1939 vs J1708)."""
    protocol: str        # "j1939" | "j1708" | "cdl" | "can2"
    frame: object        # j1939.Frame | j1708.J1708Message | cdl.CDLMessage/
                         # framesource.CdlFrame | framesource.RawCanFrame

    def to_log_line(self) -> str:
        return self.frame.to_log_line()


@dataclass
class CdlFrame:
    """A RAW buffer from a Cat Data Link (CDL) client - deliberately undecoded.

    The CDL wire format is CAT-proprietary and the receive-buffer layout of
    the RP1210 ``CAT`` protocol has not been verified against hardware yet,
    so this channel is CAPTURE-ONLY: every byte is preserved and logged
    (``cdl <hex>``), never interpreted. A decoder gets built offline from a
    real capture - not guessed, and unverified wire layouts stay in the
    private field notes rather than the public documentation.
    """
    raw: bytes
    ts_ms: int = 0

    def to_log_line(self) -> str:
        return f"cdl {self.raw.hex().upper()}"


@dataclass
class RawCanFrame:
    """A RAW CAN frame from a raw-CAN channel (protocol tag 'can2').

    Deliberately undecoded: the point is to see EVERYTHING on the wire,
    including traffic the J1939 layer doesn't handle (proprietary PGNs,
    11-bit frames, handshake/commands such as a regen initiation). Log
    format 'can2 <id>:<data>' is distinct from the J1939 replay format so
    ReplaySource never misreads it - analyse captures offline instead.
    """
    can_id: int
    data: bytes
    ts_ms: int = 0
    ext: bool = True          # True = 29-bit id, False = 11-bit

    def to_log_line(self) -> str:
        idw = 8 if self.ext else 3
        return f"can2 {self.can_id:0{idw}X}:{self.data.hex().upper()}"


class RawCdlSource(FrameSource):
    """Reads raw CDL buffers through an RP1210 ``CAT`` protocol client.

    Wrap a client built with the vendor INI's ``CAT`` protocol string and
    ``passive=True`` (listen-only - CDL has request/broadcast messages, and
    this tool transmits nothing until the format is verified). Receive-only,
    capture-only: frames arrive as CdlFrame and every read error is swallowed
    (see RawCanSource - a capture channel must never kill the session).
    """

    def __init__(self, client) -> None:
        self._client = client

    def connect(self) -> None:
        self._client.connect()

    def read_frame(self) -> Optional[CdlFrame]:
        try:
            raw = self._client.read_raw_hex()
        except Exception:                   # noqa: BLE001
            return None
        if not raw:
            return None
        try:
            data = bytes.fromhex(raw)
        except ValueError:
            return None
        if not data:
            return None
        return CdlFrame(raw=data)

    def write_frame(self, frame) -> None:
        pass                                 # receive-only channel

    def close(self) -> None:
        self._client.close()


class RawCanSource(FrameSource):
    """Reads RAW CAN frames through an RP1210 raw-CAN client (protocol
    'CAN:Baud=...'). Frames arrive as RawCanFrame - everything on the wire,
    undecoded. Receive-only.

    Wrap an already-built RP1210Source/BridgedRP1210Source that was created
    with a CAN protocol string and `passive=True` (listen-only).

    RX buffer layout (observed from RP1210 raw-CAN clients):
    [0:4] timestamp ms LE | [4] flag (01 = 29-bit ext, 00 = 11-bit standard)
    | 29-bit: [5:9] id big-endian, [9:] data | 11-bit: [5:7] id BE, [7:] data.
    """

    def __init__(self, client) -> None:
        self._client = client

    def connect(self) -> None:
        self._client.connect()

    def read_frame(self) -> Optional[RawCanFrame]:
        try:
            raw = self._client.read_raw_hex()
        except Exception:
            # A passive capture channel must never kill the session: any
            # adapter error (queue-full bursts, transient driver states) is
            # just "nothing usable this tick".
            return None
        if not raw:
            return None
        b = bytes.fromhex(raw)
        if len(b) < 9 or b[4] not in (0x00, 0x01):
            return None                      # unknown buffer variant
        ext = b[4] == 0x01
        if ext:
            can_id = int.from_bytes(b[5:9], "big")
            data = b[9:]
        else:
            can_id = int.from_bytes(b[5:7], "big")
            data = b[7:]
        if not data:
            return None
        return RawCanFrame(can_id=can_id, data=data,
                           ts_ms=int.from_bytes(b[0:4], "little"), ext=ext)

    def write_frame(self, frame) -> None:
        pass                                 # receive-only channel

    def close(self) -> None:
        self._client.close()


class CombinedSource:
    """Reads several protocol sources at once (J1939 and J1708/J1587
    simultaneously), tagging each frame with its protocol.

    ``sources`` is a list of ``(protocol, FrameSource)`` pairs. J1939 is the
    write target (requests / DTC-clear); J1708 is receive-only.

    **Every protocol is best-effort, and the connect only fails when none of
    the vehicle buses could be opened.** J1939 used to be mandatory, which
    reported a false "no adapter" on a J1587-only vehicle: there is no HS-CAN
    to open, so the address claim (which needs a bus to claim on) returned
    negative and killed the connect before the J1708 client was even tried.
    A truck from before the J1939 era is a legitimate target for this app - it
    monitors J1587 modules - so a J1708-only link is a real mode, not a
    failure. ``j1939_error`` carries the reason when that happens, for the UI.
    """

    def __init__(self, sources: list[tuple[str, FrameSource]],
                 exclusive: bool = False) -> None:
        self._sources = sources
        # exclusive=True opens ONE client and keeps it: for a driver that can
        # only serve a single session (see rp1210._single_client). The list is
        # then a preference order, not a set - J1939 first, J1708 as the
        # fallback for a vehicle that has no HS-CAN at all.
        self._exclusive = exclusive
        self._connected: set[str] = set()
        # Per-channel frame totals and the last time each channel delivered
        # anything. They make a support log say WHICH bus carried the traffic
        # and, for the capture-only channels, whether the wire view delivered
        # anything at all (a 4.2 MB USB-Link 2 capture showed the raw-CAN
        # channel stopping with ~27% of the session still to run, and no
        # evidence of it anywhere).
        self._frames: dict[str, int] = {}
        self._last_at: dict[str, float] = {}
        # Consecutive read failures per channel (see read_frame).
        self._error_streak: dict[str, int] = {}
        self.j1939_error = ""        # why J1939 did not open ("" = it did)
        # Optional progress callback (str -> None): see RP1210Source - the
        # GUI routes these to the activity line during the (blocking, on the
        # GUI thread) connect.
        self.progress = None

    def _report(self, text: str) -> None:
        if self.progress is not None:
            try:
                self.progress(text)
            except Exception:      # noqa: BLE001 - progress never breaks a connect
                pass

    def connect(self) -> None:
        self._connected = set()
        self.j1939_error = ""
        for name, src in self._sources:
            self._report(f"opening the {name} client...")
            try:
                src.connect()
                self._connected.add(name)
                connectlog.write("channel %s: open" % name)
                self._report(f"{name} client open")
            except Exception as exc:        # noqa: BLE001
                self._report(f"{name} client refused")
                connectlog.write("channel %s: FAILED (%s)" % (name, exc))
                if "ERR_HARDWARE_NOT_RESPONDING" in str(exc):
                    # The adapter itself is gone - opening the other buses just
                    # repeats a multi-second driver timeout and freezes the GUI.
                    connectlog.write("adapter not responding - aborting "
                                     "remaining channel opens")
                    break
                if name == "j1939":
                    # Not fatal: J1587-only vehicles have no HS-CAN at all,
                    # and the J1708 client is a separate, still-usable link.
                    self.j1939_error = str(exc) or "J1939 could not be opened"
                # Any non-vehicle protocol is optional: keep going without it.
                continue
            if self._exclusive:
                connectlog.write(
                    "single-client adapter: keeping the %s client only "
                    "(no second connection opened)" % name)
                self._report(f"single-client adapter: keeping the {name} "
                             f"client only")
                break
        if not ({"j1939", "j1708", "cdl"} & self._connected):
            # No vehicle bus opened (J1939, J1708 or the Cat Data Link):
            # that IS a failed connection.
            detail = self.j1939_error or "no protocol could be opened"
            self.close()
            raise RuntimeError(detail)

    def add_source(self, name: str, src: FrameSource) -> bool:
        """Open ONE more client on an already-connected source. Best-effort.

        Exists for the capture-time raw-CAN channel: the wire view is only
        useful while a capture is running, so it is not opened at connect
        time. Returns True when the client connected.

        Refused on an exclusive source - that mode exists precisely because
        the driver serves one session, so a second client is what it cannot
        take. Thread-safe by REBINDING (never mutating) the channel list: the
        reader thread's in-flight iteration keeps the old list and picks the
        new one up on its next pass; closing happens after the rebind, and the
        capture channel is wrapped in RawCanSource, which swallows every read
        error so a mid-close read can never kill the session.
        """
        if self._exclusive:
            connectlog.write(
                "channel %s: not opened - this adapter is connected with "
                "ONE client at a time (single-session driver)" % name)
            return False
        try:
            src.connect()
        except Exception as exc:                # noqa: BLE001
            connectlog.write("channel %s: FAILED (%s)" % (name, exc))
            return False
        self._sources = self._sources + [(name, src)]
        self._connected.add(name)
        connectlog.write("channel %s: open (opened on demand during the "
                         "session)" % name)
        return True

    def remove_source(self, name: str) -> None:
        """Close and drop one client (the capture channel). Best effort."""
        removed = [src for n, src in self._sources if n == name]
        if not removed:
            return
        self._sources = [pair for pair in self._sources if pair[0] != name]
        self._connected.discard(name)
        # Close AFTER the rebind so an in-flight read on the old list cannot
        # reach a client id mid-teardown (see add_source's thread note).
        for src in removed:
            try:
                src.close()
            except Exception:                 # noqa: BLE001
                pass
        connectlog.write("channel %s: closed (on-demand channel removed) "
                         "after %d frame(s)"
                         % (name, self._frames.get(name, 0)))

    def read_frame(self) -> Optional[TaggedFrame]:
        """Read one frame from whichever bus has one.

        **A read error on ONE channel must never end the session.** This used
        to be a bare `for ... src.read_frame()`, and J1939 is polled FIRST: on
        a vehicle with no HS-CAN (a pre-J1939 truck on a 6-pin plug - the 2004
        Peterbilt 379, 2026-11-25; and the 2007 Freightliner before it) an
        error from the dead J1939 client raised straight out of here, the
        reader thread reported "connection lost" and a perfectly healthy
        J1587 link was torn down before it was ever read. The CONNECT path is
        per-channel best-effort ("a connect succeeds if ANY vehicle bus
        opened"); the READ path was not, which is why two old trucks failed
        while every J1939 vehicle worked.

        Raises only when every open channel is failing, i.e. the link really
        is gone (adapter unplugged, or the driver wedged).
        """
        errored: list[tuple[str, BaseException]] = []
        readable = 0
        for name, src in self._sources:
            if name not in self._connected:
                continue
            try:
                f = src.read_frame()
            except Exception as exc:              # noqa: BLE001 - per channel
                self._note_channel_error(name, exc)
                errored.append((name, exc))
                continue
            readable += 1
            if self._error_streak.pop(name, 0) >= 100:
                connectlog.write("channel %s: reading again" % name)
            if f is not None:
                self._frames[name] = self._frames.get(name, 0) + 1
                self._last_at[name] = time.monotonic()
                return TaggedFrame(name, f)
        if errored and not readable:
            raise errored[0][1]      # nothing is readable: the link is gone
        return None

    def _note_channel_error(self, name: str, exc: BaseException) -> None:
        """Log one channel's read failure once - then only rarely.

        The point is that a support log names WHICH bus died and that the rest
        kept running; the rate limit keeps a dead channel from drowning it.
        """
        n = self._error_streak.get(name, 0) + 1
        self._error_streak[name] = n
        if n == 1:
            others = [o for o, _src in self._sources
                      if o in self._connected and o != name]
            connectlog.write(
                "channel %s: read failed (%s) - that bus is not readable; "
                "continuing on %s"
                % (name, exc, ", ".join(others) or "nothing else"))
        elif n % 5000 == 0:
            connectlog.write("channel %s: still failing after %d reads (%s)"
                             % (name, n, exc))

    def channel_stats(self) -> dict[str, tuple[int, Optional[float]]]:
        """``{channel: (frames received, seconds since its last frame)}``.

        ``None`` means "never delivered anything". Read from the GUI thread
        while the reader thread is filling the dicts: a missing key is the
        worst that can happen, and both are rebuilt only by rebinding.
        """
        now = time.monotonic()
        out: dict[str, tuple[int, Optional[float]]] = {}
        for name in set(self._connected) | set(self._frames):
            last = self._last_at.get(name)
            out[name] = (self._frames.get(name, 0),
                         None if last is None else now - last)
        return out

    def _frames_text(self) -> str:
        """Per-channel totals for the support log, e.g. 'j1939=1234, j1708=0'.

        Every channel that is (or was) open is listed, INCLUDING the ones that
        delivered nothing: 'can2=0' is the answer to "did the wire view see
        anything?", while a missing name is not.
        """
        table = self.channel_stats()
        if not table:
            return "no channel was open"
        return ", ".join("%s=%d" % (n, table[n][0]) for n in sorted(table))

    def write_frame(self, frame) -> None:
        for name, src in self._sources:
            if name == "j1939" and name in self._connected:
                src.write_frame(frame)
                return

    def send_j1708(self, mid: int, data: bytes) -> None:
        """Route an outgoing J1708/J1587 transmit to the J1708 channel."""
        for name, src in self._sources:
            if name == "j1708" and name in self._connected:
                src.send_j1708(mid, data)
                return

    def channel_connected(self, name: str) -> bool:
        """True when the named protocol's client is open ("cdl", "j1939")."""
        return name in self._connected

    def send_cdl(self, data: bytes) -> Optional[int]:
        """Transmit raw CDL bytes on the Cat Data Link channel.

        `data` is the wire message [src MID][dst MID][IID][data...] with no
        checksum/length - wire-proven framing on the CA3.
        Read requests only reach this path (the session builds them; see
        modules/cdl.py). Returns the RP1210 rc (0 = accepted), or None when
        there is no connected CDL channel.
        """
        for name, src in self._sources:
            if name == "cdl" and name in self._connected:
                rc = src.send_raw_message(data)
                connectlog.write("CDL TX %s -> rc %s"
                                 % (data.hex().upper(), rc))
                return rc
        return None

    def close(self) -> None:
        # One line per session saying which bus carried how much - the answer
        # to "did the adapter deliver anything?" without a capture.
        connectlog.write("session closed: " + self._frames_text())
        for name, src in self._sources:
            if name in self._connected:
                try:
                    src.close()
                except Exception:               # noqa: BLE001
                    pass
        self._connected = set()


class PlaybackClock:
    """Real-time clock shared by every bus of one log playback.

    The replay source releases its next frame only when this clock reaches it,
    so a 20-minute capture takes 20 minutes to play instead of being read from
    disk as fast as Python can parse it. Play/pause/loop and the player's
    elapsed/total readout all live here; the GUI thread and the reader thread
    both touch it, so every operation is lock-guarded.
    """

    def __init__(self, duration_ms: float = 0.0) -> None:
        self._lock = threading.Lock()
        self.duration_ms = float(duration_ms)
        self.loop = False
        self.finished = False
        self._started = time.monotonic()
        self._offset = 0.0        # seconds accumulated before the last pause
        self._paused = False

    @property
    def paused(self) -> bool:
        with self._lock:
            return self._paused

    def elapsed_ms(self) -> float:
        with self._lock:
            if self._paused:
                return self._offset * 1000.0
            return (self._offset + (time.monotonic() - self._started)) * 1000.0

    def pause(self) -> None:
        with self._lock:
            if not self._paused:
                self._offset += time.monotonic() - self._started
                self._paused = True

    def resume(self) -> None:
        with self._lock:
            if self._paused:
                self._started = time.monotonic()
                self._paused = False

    def restart(self) -> None:
        """Return to the start and keep running (loop, or Play after finish)."""
        with self._lock:
            self._offset = 0.0
            self._started = time.monotonic()
            self._paused = False
            self.finished = False

    def seek_ms(self, ms: float) -> None:
        """Jump the playhead to `ms` without changing the paused state."""
        with self._lock:
            ms = max(0.0, min(float(ms), self.duration_ms))
            self._offset = ms / 1000.0
            self._started = time.monotonic()
            self.finished = False


class ReplayLogSource(CombinedSource):
    """Plays a whole capture back in real time - the GUI's log player.

    ``ReplaySource`` only understands J1939 lines and hands them over as fast
    as the file can be read. This source is what File > Load Log File uses:

    * J1939, J1708/J1587 and Cat Data Link messages are all replayed in file
      order, so a capture shows every bus it recorded (the engine on J1939
      and the machine controllers on CDL, or a pre-J1939 truck on J1708);
    * each frame waits for the shared ``PlaybackClock`` to reach its logged
      elapsed time, so playback runs at the speed the vehicle produced it;
    * a capture written before the v2 format (no elapsed-ms column) is paced
      at a nominal per-frame interval instead of instantly;
    * play/pause/loop come from the clock, and ``duration_ms`` is what the
      player's progress bar reports.

    The file is scanned once for timing and counts, then streamed while
    playing - a 15 MB capture never becomes hundreds of MB of Python objects.
    """

    # Captures without timing: nominal spacing between replayed frames. The
    # capture tee writes the same J1939 message twice while the raw wire view
    # runs (RX <frame> and RX can2 <frame>), and only the first is replayed,
    # so this lands in the same range as a normally loaded 250/500 k bus.
    LEGACY_FRAME_MS = 1.0

    def __init__(self, path: str,
                 clock: Optional[PlaybackClock] = None) -> None:
        super().__init__([])
        self.path = path
        self.clock = clock or PlaybackClock()
        self.duration_ms = 0.0
        self._timestamped = False
        self._t0 = 0.0
        self._frame_count = 0
        self._protocols: set[str] = set()
        self._fh = None
        self._index = 0
        self._pending: Optional[tuple[float, str]] = None
        self._eof = False
        # Seek index: (schedule_ms, byte offset, records before that line),
        # sampled every 1000 records during the initial scan so a click on the
        # progress bar can jump into a 1.8M-line capture without rescanning
        # the whole file.
        self._checkpoints: list[tuple[float, int, int]] = []
        self._lock = threading.Lock()

    @staticmethod
    def _split(line: str):
        """``(elapsed_ms or None, protocol, tokens)`` for one capture line.

        Returns None for comments, blank lines and the raw ``can2`` wire view
        (capture-only, and a duplicate of the decoded frame beside it).
        """
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            return None
        direction = ""
        if parts[0] in ("RX", "TX"):
            direction = parts[0]
            parts = parts[1:]
        if not parts:
            return None
        t = None
        if parts[0].isdigit():
            t = float(parts[0])
            parts = parts[1:]
        if not parts:
            return None
        kind = parts[0]
        if kind == "can2":
            return None
        if kind in ("J1708", "CDL"):
            # Our own J1587 requests (TX) are not vehicle messages: replaying
            # them would register the tool's MID as a module. The CDL side
            # KEEPS its TX lines - the request/response gate needs them.
            if kind == "J1708" and direction == "TX":
                return None
            if len(parts) < 2 or ":" not in parts[1]:
                return None
            return t, kind.lower(), parts
        if ":" in kind:
            return t, "j1939", parts
        return None

    def connect(self) -> None:
        # (Re)open: do not go through close(), whose support-log line would
        # say a session ended before it ever started.
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:                  # noqa: BLE001
                pass
            self._fh = None
        count = 0
        first: Optional[float] = None
        last = 0.0
        timestamped = False
        protocols: set[str] = set()
        raw_points: list[tuple[Optional[float], int, int]] = []
        with open(self.path, "r", encoding="utf-8", errors="replace") as fh:
            while True:
                pos = fh.tell()
                line = fh.readline()
                if not line:
                    break
                rec = self._split(line)
                if rec is None:
                    continue
                t, kind, _parts = rec
                if count % 1000 == 0:
                    raw_points.append((t, pos, count))
                if t is None:
                    # Before the first stamped line, estimate; after it, hold
                    # the previous time (a mixed file has no real timeline).
                    t = last if timestamped else count * self.LEGACY_FRAME_MS
                else:
                    timestamped = True
                if first is None:
                    first = t
                last = max(last, t)
                count += 1
                protocols.add(kind)
        if count == 0:
            raise RuntimeError("The log file contains no replayable frames.")
        self._timestamped = timestamped
        self._t0 = first if first is not None else 0.0
        self._frame_count = count
        self._protocols = protocols
        self.duration_ms = max(0.0, last - self._t0)
        self._checkpoints = []
        for t, pos, index in raw_points:
            if timestamped:
                due = (t if t is not None else 0.0) - self._t0
            else:
                due = index * self.LEGACY_FRAME_MS
            self._checkpoints.append((max(0.0, due), pos, index))
        self.clock.duration_ms = max(self.duration_ms, 1.0)
        self.clock.restart()
        self._connected = set(protocols)
        self._frames.clear()
        self._last_at.clear()
        connectlog.write(
            "log playback: %s (%d frame(s), %s, %.1f s)"
            % (self.path, count,
               "recorded timing" if timestamped else "estimated timing",
               self.duration_ms / 1000.0))
        self._fh = open(self.path, "r", encoding="utf-8", errors="replace")
        self._index = 0
        self._pending = None
        self._eof = False

    def _rewind(self) -> None:
        if self._fh is not None:
            try:
                self._fh.seek(0)
            except Exception:                  # noqa: BLE001
                pass
        self._index = 0
        self._pending = None
        self._eof = False
        self.clock.restart()

    def restart(self) -> None:
        """Start this capture over from its first frame (Play after finish)."""
        with self._lock:
            self._rewind()

    def seek_ms(self, target_ms: float) -> None:
        """Jump to `target_ms` (the player's clickable progress bar).

        Finds the nearest checkpoint at/before the target, then reads forward
        (timestamps only, nothing decoded) to the first record at/after it.
        The clock is moved too, so playback continues from the click.
        """
        with self._lock:
            if self._fh is None:
                return
            target = max(0.0, min(float(target_ms), self.duration_ms))
            _due, offset, index = 0.0, 0, 0
            for checkpoint in self._checkpoints:
                if checkpoint[0] <= target:
                    _due, offset, index = checkpoint
                else:
                    break
            try:
                self._fh.seek(offset)
            except Exception:                  # noqa: BLE001
                return
            self._index = index
            self._pending = None
            self._eof = False
            while True:
                line = self._fh.readline()
                if not line:
                    self._eof = True
                    break
                rec = self._split(line)
                if rec is None:
                    continue
                t, _kind, _parts = rec
                self._index += 1
                if self._timestamped:
                    due = (t if t is not None else 0.0) - self._t0
                else:
                    due = (self._index - 1) * self.LEGACY_FRAME_MS
                if due >= target:
                    self._pending = (due, line)
                    break
            self.clock.seek_ms(target)

    def read_frame(self) -> Optional[TaggedFrame]:
        with self._lock:
            return self._read_frame_locked()

    def _read_frame_locked(self) -> Optional[TaggedFrame]:
        if self._fh is None:
            return None
        clock = self.clock
        if clock.paused:
            return None
        while True:
            if self._pending is not None:
                due, line = self._pending
                if clock.elapsed_ms() < due:
                    return None
                self._pending = None
            else:
                line = self._fh.readline()
                if not line:
                    if clock.loop and self._frame_count:
                        self._rewind()
                        continue
                    clock.finished = True
                    self._eof = True
                    return None
                rec = self._split(line)
                if rec is None:
                    continue
                t, _kind, _parts = rec
                self._index += 1
                if self._timestamped:
                    due = (t if t is not None else 0.0) - self._t0
                else:
                    due = (self._index - 1) * self.LEGACY_FRAME_MS
                if due > clock.elapsed_ms():
                    self._pending = (due, line)
                    return None
            tagged = self._decode(line)
            if tagged is None:
                continue
            self._frames[tagged.protocol] = \
                self._frames.get(tagged.protocol, 0) + 1
            self._last_at[tagged.protocol] = time.monotonic()
            return tagged

    @classmethod
    def _decode(cls, line: str) -> Optional[TaggedFrame]:
        rec = cls._split(line)
        if rec is None:
            return None
        _t, kind, parts = rec
        try:
            if kind == "j1939":
                arbid_s, _, data_s = parts[0].partition(":")
                frame = Frame.from_arbid(int(arbid_s, 16),
                                         bytes.fromhex(data_s))
            elif kind == "j1708":
                mid_s, _, body_s = parts[1].partition(":")
                body = bytes.fromhex(body_s)
                frame = J1708Message(mid=int(mid_s, 16),
                                     params=parse_params(body), raw=body)
            else:
                mid_s, _, rest = parts[1].partition(":")
                raw = bytes.fromhex(rest)
                if len(raw) < 3:
                    return None
                mid = int(mid_s, 16)
                frame = CDLMessage(mid=mid, dest=raw[0], iid=raw[1],
                                   data=raw[2:], raw=bytes([mid]) + raw)
        except ValueError:
            return None
        return TaggedFrame(kind, frame)

    @property
    def frame_count(self) -> int:
        return self._frame_count

    @property
    def timestamped(self) -> bool:
        return self._timestamped

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:                  # noqa: BLE001
                pass
        self._fh = None
        super().close()
