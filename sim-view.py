#!/usr/bin/env python3
"""Show an iOS simulator's screen in a terminal pane, live.

Needs only Xcode: frames come from `xcrun simctl io screenshot` (about 2 a
second, view only). When AXe (https://github.com/cameroncooke/AXe) is on PATH,
frames come from `axe stream-video` instead (up to 24 a second), and clicks,
drags, the scroll wheel and typing in the pane reach the simulator.

Frames are drawn with the Kitty graphics protocol: raw pixels through shared
memory, or PNG files the terminal reads from disk, so the terminal must run on
this Mac. Unchanged frames are never sent.

Usage: sim-view.py [--udid UDID] [--fps N] [--view-only] [--lead SECONDS]
       sim-view.py act [--udid UDID] <axe command and options>

`act` is for agents: it runs an AXe command (tap, swipe, type, ...) through the
viewer showing that simulator, which marks the spot in the pane first, then
prints AXe's JSON result. With no viewer running it runs AXe directly.
Keys: ctrl+q quits, ctrl+x shuts the simulator down and quits, ctrl+o presses
Home, ctrl+r redraws, ctrl+e turns inspect mode on and off. With AXe, every other
key goes to the simulator.

Inspect (AXe only): alt+click an element, or click it in inspect mode, to copy
an agent-ready description of it (label, type, id, frame, parents and an `act`
command that taps it) to the clipboard.

Stdlib only, and works with the python3 that ships with Xcode (3.9).
"""

import argparse
import base64
import fcntl
import json
import os
import queue
import re
import select
import shlex
import shutil
import socket
import socketserver
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import zlib
from multiprocessing import resource_tracker, shared_memory

IMAGE_ID = 7031  # Kitty image id for every frame; replaced in place.
TAP_SLOP = 8.0  # points a press may move and still count as a tap
LONG_PRESS = 0.5  # seconds held before a still press becomes a long press
MARK_HOLD = 0.7  # seconds a marker stays after the agent's action
# Agent sockets: short paths (Unix sockets allow ~104 bytes), one folder per user.
SOCK_DIR = "/tmp/sim-view-%d" % os.getuid()


def sock_path(udid):
    return os.path.join(SOCK_DIR, udid + ".sock")


LOG = os.environ.get("SIM_VIEW_LOG")  # a file path, for debugging


def log(*parts):
    if LOG:
        with open(LOG, "a") as f:
            f.write("%.3f %s\n" % (time.time(), " ".join(str(p) for p in parts)))


def run(argv):
    return subprocess.run(argv, capture_output=True, text=True)


# ---------------------------------------------------------------- devices


def pick_device(udid):
    out = run(["xcrun", "simctl", "list", "devices", "available", "-j"])
    if out.returncode != 0:
        sys.exit("xcrun simctl failed; is Xcode installed?\n" + out.stderr)
    devices = []
    for runtime, items in json.loads(out.stdout)["devices"].items():
        for d in items:
            d["runtime"] = runtime
            devices.append(d)
    if udid:
        for d in devices:
            if d["udid"] == udid:
                return d
        sys.exit("no available simulator with UDID " + udid)
    booted = [d for d in devices if d["state"] == "Booted"]
    phones = [d for d in booted if d["name"].startswith("iPhone")]
    if phones or booted:
        return (phones or booted)[0]
    # Nothing booted: boot an iPhone on the newest iOS runtime.
    ios = [d for d in devices if "iOS" in d["runtime"] and d["name"].startswith("iPhone")]
    if not ios:
        sys.exit("no iPhone simulators; create one in Xcode first")
    ios.sort(key=lambda d: [int(n) for n in re.findall(r"\d+", d["runtime"])], reverse=True)
    d = ios[0]
    print("Booting " + d["name"] + "...", flush=True)
    result = run(["xcrun", "simctl", "boot", d["udid"]])
    if result.returncode != 0:
        sys.exit("couldn't boot %s: %s" % (d["name"], result.stderr.strip()))
    run(["xcrun", "simctl", "bootstatus", d["udid"]])
    return d


class Axe:
    """One `axe serve` process: send a command line, read its JSON line."""

    def __init__(self, udid):
        self.proc = subprocess.Popen(
            ["axe", "serve", "--udid", udid],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        self.lock = threading.Lock()
        ready = self.proc.stdout.readline()
        if '"ready":true' not in ready:
            raise RuntimeError("axe serve didn't start: " + ready.strip())

    def call_raw(self, *args):
        """Runs one command and returns AXe's whole JSON reply."""
        args = [str(a) for a in args]
        # serve reads one command per line and answers each with one line, so a
        # newline in an argument, or an empty command, would put every later
        # reply out of step.
        if not args or not args[0].strip():
            raise ValueError("empty command")
        if any("\n" in a or "\r" in a for a in args):
            raise ValueError("arguments can't contain line breaks")
        with self.lock:
            self.proc.stdin.write(" ".join(shlex.quote(a) for a in args) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("axe serve exited")
        return json.loads(line)

    def call(self, *args):
        reply = self.call_raw(*args)
        if reply.get("didError"):
            raise RuntimeError(reply.get("error", {}).get("message", "axe error"))
        return reply.get("data", {}).get("result", {})

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=2)
        except Exception:
            self.proc.kill()


# ---------------------------------------------------------------- capture


def png_size(path):
    with open(path, "rb") as f:
        head = f.read(24)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    return struct.unpack(">II", head[16:24])


class Capture(threading.Thread):
    """PNG screenshots, each to a new file (a terminal may cache an image by its
    path). Unchanged frames are dropped, and capture slows down while the screen
    is still. `latest` is the newest frame, as a dict."""

    IDLE_INTERVAL = 0.5  # seconds between captures once the screen is still

    def __init__(self, udid, axe, fps, tmp):
        super().__init__(daemon=True)
        self.udid, self.axe, self.tmp = udid, axe, tmp
        self.interval = 1.0 / fps
        self.latest = None
        self.error = None
        self.failed = False
        self.stop = threading.Event()
        self.wake_up = threading.Event()
        self.seq = 0
        self.still = 0  # unchanged captures in a row
        self.last = None

    def wake(self):
        """Back to full speed: input is coming, the screen is about to change."""
        self.still = 0
        self.wake_up.set()

    def grab(self, path):
        if self.axe:
            self.axe.call("screenshot", "--output", path)
        else:
            out = run(["xcrun", "simctl", "io", self.udid, "screenshot", "--type=png", path])
            if out.returncode != 0:
                raise RuntimeError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else "simctl failed")

    def run(self):
        while not self.stop.is_set():
            start = time.time()
            path = os.path.join(self.tmp, "frame%d.png" % self.seq)
            try:
                self.grab(path)
                with open(path, "rb") as f:
                    data = f.read()
                self.error = None
                if data == self.last:
                    os.remove(path)
                    self.still += 1
                else:
                    self.last = data
                    self.still = 0
                    w, h = png_size(path)
                    self.latest = {"kind": "png", "path": path, "w": w, "h": h, "iw": w, "ih": h, "seq": self.seq}
                    self.seq += 1
                    old = os.path.join(self.tmp, "frame%d.png" % (self.seq - 4))
                    if os.path.exists(old):
                        os.remove(old)
            except Exception as e:  # keep trying; the simulator may be rebooting
                self.error = str(e)
                self.stop.wait(1)
            interval = self.interval if self.still < 3 else max(self.interval, self.IDLE_INTERVAL)
            self.wake_up.wait(max(0, interval - (time.time() - start)))
            self.wake_up.clear()


class StreamCapture(threading.Thread):
    """Raw frames from `axe stream-video --format bgra`, scaled to the pane: no
    PNG to encode or decode. Rows are padded to a multiple of 16 pixels, and the
    padding holds leftover bytes, so it is cleared to transparent. Unchanged
    frames are dropped. Sets `failed` if the stream doesn't look as expected, so
    the viewer can fall back to screenshots."""

    def __init__(self, udid, native, scale, fps):
        super().__init__(daemon=True)
        self.udid, self.native, self.fps = udid, native, fps
        self.scale_arg = "%.4f" % scale
        scale = float(self.scale_arg)  # the same double AXe parses
        self.w = int(native[0] * scale)
        self.h = int(native[1] * scale)
        self.stride = (self.w + 15) // 16 * 16
        self.latest = None
        self.error = None
        self.failed = False
        self.stop = threading.Event()
        self.seq = 0
        self.proc = None

    def wake(self):
        pass

    def looks_right(self, frame):
        """The screen's pixels are opaque at both ends of the first, middle and
        last rows: a wrong frame size would shift them into the padding."""
        row_bytes = self.stride * 4
        for y in (0, self.h // 2, self.h - 1):
            row = frame[y * row_bytes:(y + 1) * row_bytes]
            if row[3] != 255 or row[(self.w - 1) * 4 + 3] != 255:
                return False
        return True

    def run(self):
        size = self.stride * self.h * 4
        try:
            self.proc = subprocess.Popen(
                ["axe", "stream-video", "--udid", self.udid, "--format", "bgra",
                 "--fps", str(self.fps), "--scale", self.scale_arg],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
            )
            stream = self.proc.stdout
            pad = (self.stride - self.w) * 4
            pads = range(self.w * 4, size, self.stride * 4)  # where each row's padding starts
            blank = bytes(pad)
            last = None
            checked = False
            while not self.stop.is_set():
                frame = bytearray(size)
                view, got = memoryview(frame), 0
                while got < size:
                    n = stream.readinto(view[got:])
                    if not n:
                        raise RuntimeError("the video stream ended")
                    got += n
                if not checked:
                    if not self.looks_right(frame):
                        raise ValueError("unexpected frame layout")
                    checked = True
                if frame == last:
                    continue
                last = frame
                rgba = bytearray(frame)  # BGRA to RGBA: swap blue and red
                rgba[0::4] = frame[2::4]
                rgba[2::4] = frame[0::4]
                if pad:
                    for start in pads:
                        rgba[start:start + pad] = blank
                self.latest = {"kind": "raw", "data": bytes(rgba), "w": self.w, "h": self.h,
                               "iw": self.stride, "ih": self.h, "seq": self.seq}
                self.seq += 1
                self.error = None
        except Exception as e:
            if not self.stop.is_set():
                log("stream failed:", e)
                self.error = str(e)
                self.failed = True
        finally:
            self.close()

    def close(self):
        self.stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except Exception:
                self.proc.kill()


# ---------------------------------------------------------------- terminal


def out(s):
    os.write(1, s.encode())


def kitty(control, payload=""):
    out("\x1b_G" + control + (";" + payload if payload else "") + "\x1b\\")


class Input:
    """Splits stdin into Kitty replies, mouse events, DECRQM replies and keys."""

    APC = re.compile(rb"\x1b_G([^;\x1b]*)(?:;([^\x1b]*))?\x1b\\")
    MOUSE = re.compile(rb"\x1b\[<(\d+);(\d+);(\d+)([Mm])")
    DECRQM = re.compile(rb"\x1b\[\?(\d+);(\d+)\$y")
    CSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")
    SS3 = re.compile(rb"\x1bO[A-Z]")

    def __init__(self):
        self.buf = b""

    def feed(self, data):
        self.buf += data
        events = []
        while self.buf:
            b = self.buf
            if b[0:1] != b"\x1b":
                end = b.find(b"\x1b")
                end = len(b) if end < 0 else end
                events.append(("text", b[:end]))
                self.buf = b[end:]
                continue
            for kind, pat in (("kitty", self.APC), ("mouse", self.MOUSE), ("mode", self.DECRQM), ("csi", self.CSI), ("ss3", self.SS3)):
                m = pat.match(b)
                if m:
                    events.append((kind, m))
                    self.buf = b[m.end():]
                    break
            else:
                if len(b) == 1:
                    # A lone escape: wait a moment for the rest of a sequence.
                    break
                if b[1:2] in (b"[", b"_", b"O") and len(b) < 64:
                    break  # incomplete sequence
                events.append(("esc", None))
                self.buf = b[1:]
        return events

    def flush_lone_escape(self):
        if self.buf == b"\x1b":
            self.buf = b""
            return [("esc", None)]
        return []


# HID keycodes for keys that aren't plain text.
KEYS = {
    b"\r": 40, b"\n": 40, b"\x7f": 42, b"\x08": 42, b"\t": 43,
}
ARROWS = {b"A": 82, b"B": 81, b"C": 79, b"D": 80}


class Viewer:
    def __init__(self, args):
        self.device = pick_device(args.udid)
        self.udid = self.device["udid"]
        self.tmp = tempfile.mkdtemp(prefix="sim-view-")
        self.axe = None
        self.input_axe = None
        if shutil.which("axe"):
            try:
                self.axe = Axe(self.udid)  # frames
                if not args.view_only:
                    self.input_axe = Axe(self.udid)  # input, so taps never wait on a frame
            except Exception as e:
                print("AXe unavailable, using simctl: %s" % e, flush=True)
                self.close_axe()
        self.fps = args.fps
        self.stream_ok = self.axe is not None and not args.no_stream
        self.native = None  # the screen's size in pixels, for the stream
        self.shm_ok = True  # send raw frames through shared memory
        self.capture = None
        self.inputs = Input()
        self.queue = queue.Queue()
        self.points = None  # (width, height) of the screen in points
        self.points_for = None  # image size points was read for
        self.box = None  # (col, row, cols, rows) where the image is drawn
        self.cell = (8.0, 16.0)
        self.pixel_mouse = False
        self.press = None  # (x, y, time) in points
        self.wheel = [0, None, 0.0]  # pending wheel steps, last point, deadline
        self.text = b""
        self.dirty = True
        self.awaiting = 0.0  # when we sent the frame Rex hasn't answered yet
        self.drawn_seq = -1
        self.message = ""
        self.message_until = 0.0
        self.status_dirty = False
        self.rows_cols = (24, 80)
        self.shown_error = None
        self.shutdown = False  # shut the simulator down on exit (ctrl+x)
        self.lead = args.lead  # seconds a marker shows before the agent's action
        self.marker = None  # {"points": [(x, y)], "until": time} in points
        self.marker_dirty = False
        self.marker_cells = []  # (row, col) cells the marker is drawn in
        self.server = None
        self.sock = None
        self.inspect = False  # ctrl+e: clicks copy elements instead of tapping

    def close_axe(self):
        for a in (self.axe, self.input_axe):
            if a:
                a.close()
        self.axe = self.input_axe = None

    # ---------------------------------------------------------- capture

    def stream_scale(self):
        """The stream scale that fills the pane's image area, in pixels."""
        rows, cols = self.winsize()
        cw, ch = self.cell
        pw, ph = self.native
        scale = min(cols * cw / pw, max(1, rows - 1) * ch / ph)
        return min(0.95, max(0.2, scale))  # 1 pads the height too; stay below

    def read_native(self):
        s = self.axe.call("displays")["activeScreen"]
        w, h = s["width"] * s["scale"], s["height"] * s["scale"]
        if s.get("orientation", "portrait").startswith("landscape") and w < h:
            w, h = h, w
        return (int(round(w)), int(round(h)))

    def start_capture(self):
        """The raw stream when AXe can give one, else PNG screenshots."""
        old = self.capture
        if old:
            old.stop.set()
            if isinstance(old, StreamCapture):
                old.close()
        if self.stream_ok:
            try:
                self.native = self.read_native()
                self.capture = StreamCapture(self.udid, self.native, self.stream_scale(), max(1, min(30, int(round(self.fps or 24)))))
                self.capture.start()
                log("capture: stream", self.native, self.capture.scale_arg, self.capture.stride, self.capture.h)
                return
            except Exception as e:
                log("stream unavailable:", e)
                self.stream_ok = False
        self.capture = Capture(self.udid, self.axe, self.fps or (10 if self.axe else 2), self.tmp)
        self.capture.start()
        log("capture: screenshots")

    def check_capture(self):
        """Falls back when the stream fails; restarts it when the pane's size or
        the screen's orientation needs another scale."""
        cap = self.capture
        if isinstance(cap, StreamCapture):
            if cap.failed:
                self.note("video stream failed (%s); using screenshots" % cap.error, 5)
                self.stream_ok = False
                self.start_capture()
                return
            if time.time() - getattr(self, "checked_at", 0) < 1.5:
                return
            self.checked_at = time.time()
            try:
                native = self.read_native()
            except Exception:
                return
            scale = self.stream_scale() if native == self.native else None
            if native != self.native or abs(scale - float(cap.scale_arg)) / float(cap.scale_arg) > 0.15:
                log("capture: restart for", native, scale)
                self.start_capture()

    # ---------------------------------------------------------- layout

    def winsize(self):
        rows, cols, xpix, ypix = struct.unpack("HHHH", fcntl.ioctl(1, termios.TIOCGWINSZ, b"\0" * 8))
        if xpix and ypix:
            self.cell = (xpix / cols, ypix / rows)
        return rows, cols

    def layout(self, iw, ih):
        rows, cols = self.winsize()
        cw, ch = self.cell
        avail_rows = max(1, rows - 1)  # the last row is the status line
        scale = min(cols * cw / iw, avail_rows * ch / ih)
        c = max(1, int(iw * scale / cw))
        r = max(1, int(ih * scale / ch))
        return ((cols - c) // 2, 0, c, r), rows, cols

    def to_points(self, x, y):
        """Pane position (1-based cells, or pixels) to simulator points, or None."""
        if not self.box or not self.points:
            return None
        col, row, c, r = self.box
        cw, ch = self.cell
        if self.pixel_mouse:
            fx = (x - col * cw) / (c * cw)
            fy = (y - row * ch) / (r * ch)
        else:
            fx = (x - 1 - col + 0.5) / c
            fy = (y - 1 - row + 0.5) / r
        fx /= self.content_x()  # the image's padded columns hold no screen
        if not (0 <= fx <= 1 and 0 <= fy <= 1):
            return None
        return fx * self.points[0], fy * self.points[1]

    def content_x(self):
        """The share of the image's width that is screen, not row padding."""
        frame = self.capture.latest if self.capture else None
        return frame["w"] / frame["iw"] if frame else 1.0

    def read_points(self, iw, ih):
        """Screen size in points, re-read when the image's shape changes (rotation)."""
        if self.points_for == (iw, ih):
            return
        self.points_for = (iw, ih)
        self.points = None
        if self.input_axe:
            try:
                s = self.input_axe.call("displays")["activeScreen"]
                w, h = s["width"], s["height"]
                # Points follow the orientation; match the image's.
                if (w > h) != (iw > ih):
                    w, h = h, w
                self.points = (float(w), float(h))
            except Exception as e:
                self.note("can't read the screen size: %s" % e)

    # ---------------------------------------------------------- drawing

    def note(self, text, seconds=3):
        self.message = text
        self.message_until = time.time() + seconds
        self.status_dirty = True

    def status(self, rows, cols):
        name = self.device["name"]
        if self.input_axe:
            mode = "AXe: click, drag, scroll, type"
        elif self.axe:
            mode = "view only"
        else:
            mode = "view only (install AXe to interact)"
        keys = "^Q quit  ^X shut down  ^O home  ^R redraw  ^E inspect"
        if self.inspect:
            mode = "INSPECT: click an element to copy it"
        msg = self.message if time.time() < self.message_until else ""
        if self.capture and self.capture.error and not self.capture.failed:
            msg = "capture failed: " + self.capture.error
        text = "  ".join(p for p in (name, mode, keys, msg or self.udid) if p)
        out("\x1b[%d;1H\x1b[2K\x1b[7m %s\x1b[0m" % (rows, text[: max(0, cols - 2)]))

    def draw(self):
        frame = self.capture.latest
        if not frame:
            out("\x1b[H\x1b[2KWaiting for the first frame from %s..." % self.device["name"])
            return
        iw, ih, seq = frame["iw"], frame["ih"], frame["seq"]
        self.read_points(frame["w"], frame["h"])
        box, rows, cols = self.layout(iw, ih)
        if box != self.box or self.dirty:
            out("\x1b[2J")
            self.box = box
            self.marker_cells = []
            self.marker_dirty = True
        col, row, c, r = box
        out("\x1b[%d;%dH" % (row + 1, col + 1))
        place = "i=%d,p=1,c=%d,r=%d,C=1,z=-1" % (IMAGE_ID, c, r)
        if frame["kind"] == "png":
            kitty("a=T,t=f,f=100," + place, base64.b64encode(frame["path"].encode()).decode())
        else:
            self.send_raw(frame, place)
        self.awaiting = time.time()
        self.drawn_seq = (seq, id(self.capture))
        log("draw", seq, iw, ih, box, self.cell, "pixel_mouse" if self.pixel_mouse else "")
        self.rows_cols = (rows, cols)
        self.status(rows, cols)
        self.dirty = False
        self.status_dirty = False

    def send_raw(self, frame, place):
        """An RGBA frame: through shared memory (the terminal reads and removes
        it), or zlib-compressed inline if the terminal refused that."""
        data = frame["data"]
        size = "f=32,s=%d,v=%d" % (frame["iw"], frame["ih"])
        if self.shm_ok:
            try:
                shm = shared_memory.SharedMemory(create=True, size=len(data))
                shm.buf[:len(data)] = data
                name = shm._name  # with its leading slash, as shm_open wants
                try:
                    resource_tracker.unregister(name, "shared_memory")  # the terminal unlinks it
                except Exception:
                    pass
                shm.close()
                self.last_shm = name
                kitty("a=T,t=s,%s,S=%d,%s" % (size, len(data), place), base64.b64encode(name.encode()).decode())
                return
            except Exception as e:
                log("shared memory failed:", e)
                self.shm_ok = False
        payload = base64.b64encode(zlib.compress(data, 1)).decode()
        chunks = [payload[i:i + 4096] for i in range(0, len(payload), 4096)] or [""]
        for i, chunk in enumerate(chunks):
            more = 1 if i < len(chunks) - 1 else 0
            control = ("a=T,%s,o=z,%s,m=%d" % (size, place, more)) if i == 0 else "m=%d" % more
            kitty(control, chunk)

    # ---------------------------------------------------------- input

    def send(self, *args):
        log("send", *args)
        if self.capture:
            self.capture.wake()
        if self.input_axe:
            self.queue.put(("user", args))

    def input_worker(self):
        """Sends input to the simulator one command at a time, in order: the
        user's and the agents' share this queue."""
        while True:
            item = self.queue.get()
            if item is None or not self.input_axe:
                return
            kind, payload = item
            if kind == "agent":
                self.run_agent(payload)
                continue
            if kind == "inspect":
                self.run_inspect(*payload)
                continue
            try:
                self.input_axe.call(*payload)
            except Exception as e:
                self.note("%s failed: %s" % (payload[0], e))

    # ---------------------------------------------------------- agents

    def run_agent(self, job):
        """An agent's command: mark the spot, wait, run it, return AXe's reply."""
        args = job["args"]
        try:
            points = self.marker_points(args)
        except Exception as e:  # a marker is a nicety; never let it block the action
            log("agent", "no marker:", e)
            points = []
        try:
            log("agent", "mark", points, *args)
            self.note("agent: " + describe(args), 3)
            if points:
                self.marker = {"points": points, "until": None}
                self.marker_dirty = True
                time.sleep(self.lead)
            reply = self.input_axe.call_raw(*args)
        except Exception as e:
            reply = {"command": args[0] if args else "", "didError": True, "error": {"message": str(e)}}
        if self.marker:
            self.marker["until"] = time.time() + MARK_HOLD
        log("agent", "done", "error" if reply.get("didError") else "ok")
        job["reply"] = reply
        job["done"].set()

    def run_inspect(self, x, y):
        """Copies the element at (x, y) points, described for an agent, and outlines it."""
        try:
            tree = self.input_axe.call("describe-ui")
        except Exception as e:
            self.note("inspect failed: %s" % e, 4)
            return
        chain = element_at(tree, x, y)
        if not chain:
            self.note("no element here", 3)
            return
        node = chain[-1]
        text = element_report(chain, self.device["name"], self.udid)
        try:
            subprocess.run(["pbcopy"], input=text.encode(), check=True)
        except Exception as e:
            self.note("couldn't copy: %s" % e, 4)
            return
        log("inspect", (x, y), node_name(node))
        frame = element_frame(node)
        if frame:
            self.marker = {"rect": frame, "until": time.time() + 1.5}
            self.marker_dirty = True
        self.note("copied: " + node_name(node), 4)

    def marker_points(self, args):
        """Where an AXe command will touch, in points: one spot, or a path."""
        opts = parse_opts(args[1:])
        num = lambda k: float(opts[k]) if k in opts else None
        cmd = args[0]
        if cmd in ("tap", "touch"):
            x, y = num("-x"), num("-y")
            if x is not None and y is not None:
                return [(x, y)]
            if cmd == "tap":
                spot = self.find_element(opts)
                return [spot] if spot else []
        if cmd in ("swipe", "drag"):
            sx, sy, ex, ey = num("--start-x"), num("--start-y"), num("--end-x"), num("--end-y")
            if None not in (sx, sy, ex, ey):
                n = 8
                return [(sx + (ex - sx) * i / n, sy + (ey - sy) * i / n) for i in range(n + 1)]
        return []

    def find_element(self, opts):
        """The centre of the one element a label/id/value tap names, if exactly one matches."""
        keys = {"--label": "AXLabel", "--id": "AXUniqueId", "--value": "AXValue"}
        wanted = {keys[k]: v for k, v in opts.items() if k in keys}
        if not wanted:
            return None
        tree = self.input_axe.call("describe-ui")
        matches = []

        def walk(node):
            if isinstance(node, dict):
                if all(node.get(k) == v for k, v in wanted.items()):
                    frame = element_frame(node)
                    if frame and frame[2] > 0 and frame[3] > 0:
                        matches.append(frame)
                for child in node.get("children") or []:
                    walk(child)
            elif isinstance(node, list):
                for child in node:
                    walk(child)

        walk(tree)
        if len(matches) != 1:
            return None
        x, y, w, h = matches[0]
        return (x + w / 2, y + h / 2)

    def to_cell(self, x, y):
        """Simulator points to a (row, col) cell in the pane, 0-based, or None."""
        if not self.box or not self.points:
            return None
        col, row, c, r = self.box
        cx = col + int(x / self.points[0] * c * self.content_x())
        cy = row + int(y / self.points[1] * r)
        if not (col <= cx < col + c and row <= cy < row + r):
            return None
        return cy, cx

    def draw_marker(self):
        """Erases the old marker and draws the current one. Only the main loop
        calls this, so drawing never interleaves with a frame."""
        self.marker_dirty = False
        for row, col in self.marker_cells:
            out("\x1b[%d;%dH " % (row + 1, col + 1))
        self.marker_cells = []
        if not self.marker:
            return
        if "rect" in self.marker:
            self.draw_outline(*self.marker["rect"])
            return
        cells = []
        for x, y in self.marker["points"]:
            cell = self.to_cell(x, y)
            if cell and cell not in cells:
                cells.append(cell)
        # Foreground colour only, so the frame still shows around the glyph.
        for i, (row, col) in enumerate(cells):
            glyph = "\u25c9" if i == len(cells) - 1 else "\u2022"
            out("\x1b[%d;%dH\x1b[1;38;5;208m%s\x1b[0m" % (row + 1, col + 1, glyph))
        self.marker_cells = cells

    def draw_outline(self, x, y, w, h):
        """A box of line glyphs around an element (points), clipped to the image."""
        col, row, c, r = self.box
        cw_frac = self.content_x()
        to_col = lambda px: col + min(c - 1, max(0, int(px / self.points[0] * c * cw_frac)))
        to_row = lambda py: row + min(r - 1, max(0, int(py / self.points[1] * r)))
        left, right = to_col(x), to_col(x + w - 0.01)
        top, bottom = to_row(y), to_row(y + h - 0.01)
        glyphs = {}
        for cx in range(left, right + 1):
            glyphs[(top, cx)] = "\u2500"
            glyphs[(bottom, cx)] = "\u2500"
        for cy in range(top, bottom + 1):
            glyphs[(cy, left)] = "\u2502"
            glyphs[(cy, right)] = "\u2502"
        glyphs[(top, left)], glyphs[(top, right)] = "\u250c", "\u2510"
        glyphs[(bottom, left)], glyphs[(bottom, right)] = "\u2514", "\u2518"
        for (cy, cx), glyph in glyphs.items():
            out("\x1b[%d;%dH\x1b[1;38;5;51m%s\x1b[0m" % (cy + 1, cx + 1, glyph))
        self.marker_cells = list(glyphs)

    def start_server(self):
        """Listens for `sim-view.py act` on a socket named for this simulator."""
        try:
            os.makedirs(SOCK_DIR, mode=0o700, exist_ok=True)
            if os.stat(SOCK_DIR).st_uid != os.getuid():
                raise RuntimeError(SOCK_DIR + " belongs to another user")
            path = sock_path(self.udid)
            if os.path.exists(path):
                if connect(path):
                    self.note("another viewer takes agent commands for this simulator", 5)
                    return
                os.unlink(path)  # left by a viewer that died
            viewer = self

            class Handler(socketserver.StreamRequestHandler):
                def handle(self):
                    try:
                        request = json.loads(self.rfile.readline() or b"{}")
                        args = strip_udid([str(a) for a in request.get("args") or []])
                    except Exception as e:
                        args, reply = None, {"didError": True, "error": {"message": "bad request: %s" % e}}
                    if args is not None:
                        job = {"args": args, "done": threading.Event(), "reply": None}
                        viewer.queue.put(("agent", job))
                        job["done"].wait(120)
                        reply = job["reply"] or {"didError": True, "error": {"message": "timed out"}}
                    self.wfile.write((json.dumps(reply) + "\n").encode())

            class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
                daemon_threads = True

            self.server = Server(path, Handler)
            self.sock = path
            threading.Thread(target=self.server.serve_forever, daemon=True).start()
        except Exception as e:
            self.note("agent channel off: %s" % e, 5)

    def flush_text(self):
        if self.text:
            text = self.text.decode("utf-8", "replace")
            self.text = b""
            self.send("type", text)

    def on_mouse(self, m):
        code, x, y, kind = int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4).decode()
        pt = self.to_points(x, y)
        if code & 64:  # wheel: 64 up, 65 down
            if pt:
                step = -1 if (code & 1) == 0 else 1
                self.wheel[0] += step
                self.wheel[1] = pt
                self.wheel[2] = time.time() + 0.12
            return
        if code & 32 or (code & 3) != 0:  # left button only; drags are judged on release
            return
        if kind == "M":
            self.press = (pt, time.time()) if pt else None
            return
        if not self.press:
            return
        (sx, sy), t0 = self.press
        self.press = None
        end = pt or (sx, sy)
        ex, ey = end
        held = time.time() - t0
        still = abs(ex - sx) <= TAP_SLOP and abs(ey - sy) <= TAP_SLOP
        if still and (self.inspect or code & 8):  # inspect mode, or alt+click
            if self.input_axe:
                self.queue.put(("inspect", (sx, sy)))
            return
        if still:
            if held >= LONG_PRESS:
                self.send("touch", "-x", round(sx, 1), "-y", round(sy, 1), "--down", "--up", "--delay", round(held, 2))
            else:
                self.send("tap", "-x", round(sx, 1), "-y", round(sy, 1))
        else:
            self.send(
                "swipe", "--start-x", round(sx, 1), "--start-y", round(sy, 1),
                "--end-x", round(ex, 1), "--end-y", round(ey, 1),
                "--duration", round(min(max(held, 0.1), 1.5), 2),
            )

    def flush_wheel(self):
        steps, pt, deadline = self.wheel
        if not steps or time.time() < deadline:
            return
        self.wheel = [0, None, 0.0]
        x, y = pt
        # Wheel up shows content above, so the finger moves down the screen.
        dist = max(-300.0, min(300.0, -steps * 40.0))
        y0 = min(max(y - dist / 2, 1), self.points[1] - 1)
        y1 = min(max(y + dist / 2, 1), self.points[1] - 1)
        self.send("swipe", "--start-x", round(x, 1), "--start-y", round(y0, 1),
                  "--end-x", round(x, 1), "--end-y", round(y1, 1), "--duration", 0.2)

    def on_key(self, data):
        """Plain bytes: control keys act here, the rest is typed."""
        for i in range(len(data)):
            ch = data[i:i + 1]
            if ch == b"\x11" or ch == b"\x03":  # ctrl+q, ctrl+c
                raise SystemExit
            if ch == b"\x18":  # ctrl+x
                self.shutdown = True
                raise SystemExit
            if ch == b"\x0f":  # ctrl+o
                self.flush_text()
                self.send("button", "home")
            elif ch == b"\x12":  # ctrl+r
                self.dirty = True
            elif ch == b"\x05":  # ctrl+e
                self.inspect = not self.inspect
                self.status_dirty = True
            elif ch in KEYS:
                self.flush_text()
                self.send("key", KEYS[ch])
            elif ch >= b" " or ch[0] >= 0x80:
                self.text += ch
        self.flush_text()

    def handle(self, events):
        for kind, m in events:
            if kind == "kitty":
                if (b"i=%d" % IMAGE_ID) in m.group(1).split(b","):
                    self.awaiting = 0.0
                    reply = (m.group(2) or b"").decode(errors="replace")
                    log("kitty", reply)
                    if reply != "OK":
                        if self.shm_ok and getattr(self, "last_shm", None):
                            # The terminal didn't take shared memory: send inline from now on.
                            self.shm_ok = False
                            try:
                                shared_memory.SharedMemory(name=self.last_shm.lstrip("/")).unlink()
                            except Exception:
                                pass
                            self.dirty = True
                            log("shared memory refused:", reply)
                        else:
                            self.note("terminal: " + reply, 5)
            elif kind == "mode":
                if m.group(1) == b"1016" and m.group(2) in (b"1", b"2", b"3"):
                    self.pixel_mouse = True
                    out("\x1b[?1016h")
            elif kind == "mouse":
                self.on_mouse(m)
            elif kind in ("csi", "ss3"):
                final = m.group(0)[-1:]
                if final in ARROWS and self.input_axe:
                    self.send("key", ARROWS[final])
            elif kind == "esc":
                self.send("key", 41)
            elif kind == "text" and self.input_axe:
                self.on_key(m)
            elif kind == "text":
                if b"\x18" in m:
                    self.shutdown = True
                    raise SystemExit
                if b"\x11" in m or b"\x03" in m:
                    raise SystemExit
                if b"\x12" in m:
                    self.dirty = True
                if b"\x05" in m:
                    self.note("inspect needs AXe: brew install cameroncooke/axe/axe", 4)

    # ---------------------------------------------------------- main loop

    def loop(self):
        fd = 0
        self.start_capture()
        threading.Thread(target=self.input_worker, daemon=True).start()
        out("\x1b[?1049h\x1b[?25l\x1b[2J")
        if self.input_axe:
            out("\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[?1016$p")
            self.start_server()
        resized = []
        signal.signal(signal.SIGWINCH, lambda *_: resized.append(1))
        esc_since = 0.0
        while True:
            if resized:
                resized.clear()
                self.dirty = True
            self.check_capture()
            frame = self.capture.latest
            # Draw a new frame once the terminal has answered the last one
            # (or hasn't within a second).
            waiting = self.awaiting and time.time() - self.awaiting < 1.0
            if not waiting and ((frame and (frame["seq"], id(self.capture)) != self.drawn_seq) or self.dirty):
                self.draw()
            elif self.dirty and not frame:
                self.draw()
            if self.capture.error != self.shown_error:
                self.shown_error = self.capture.error
                self.status_dirty = True
            if self.status_dirty or (self.message and time.time() > self.message_until):
                if self.message and time.time() > self.message_until:
                    self.message = ""
                self.status_dirty = False
                self.status(*self.rows_cols)
            marker = self.marker
            if marker and marker["until"] and time.time() > marker["until"]:
                self.marker = None
                self.marker_dirty = True
            if self.marker_dirty and self.box:
                self.draw_marker()
            if self.wheel[0]:
                self.flush_wheel()
            try:
                ready, _, _ = select.select([fd], [], [], 0.03)
            except InterruptedError:
                continue
            if ready:
                data = os.read(fd, 65536)
                if not data:
                    return
                if not data.startswith(b"\x1b_G"):
                    log("in", repr(data))
                self.handle(self.inputs.feed(data))
                esc_since = time.time() if self.inputs.buf == b"\x1b" else 0.0
            elif esc_since and time.time() - esc_since > 0.05:
                esc_since = 0.0
                self.handle(self.inputs.flush_lone_escape())

    def cleanup(self):
        if self.capture:
            self.capture.stop.set()
            if isinstance(self.capture, StreamCapture):
                self.capture.close()
        self.queue.put(None)
        if self.server:
            self.server.server_close()
            if self.sock and os.path.exists(self.sock):
                os.unlink(self.sock)
        out("\x1b[?1016l\x1b[?1006l\x1b[?1002l\x1b[?1000l")
        kitty("a=d,d=I,i=%d,q=2" % IMAGE_ID)
        out("\x1b[?25h\x1b[?1049l")
        self.close_axe()
        shutil.rmtree(self.tmp, ignore_errors=True)


def parse_opts(args):
    """`--name value` and `-x value` pairs from an AXe command line."""
    opts = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and i + 1 < len(args) and not args[i + 1].startswith("--"):
            opts[a] = args[i + 1]
            i += 2
        else:
            i += 1
    return opts


def strip_udid(args):
    """Removes --udid VALUE: the viewer's AXe is already bound to its simulator."""
    out_args, i = [], 0
    while i < len(args):
        if args[i] == "--udid":
            i += 2
        elif args[i].startswith("--udid="):
            i += 1
        else:
            out_args.append(args[i])
            i += 1
    return out_args


def element_frame(node):
    """An accessibility node's (x, y, w, h) in points."""
    f = node.get("frame")
    if isinstance(f, dict):
        return (f.get("x", 0), f.get("y", 0), f.get("width", 0), f.get("height", 0))
    m = re.match(r"\{\{([-\d.]+), ([-\d.]+)\}, \{([-\d.]+), ([-\d.]+)\}\}", node.get("AXFrame") or "")
    return tuple(float(v) for v in m.groups()) if m else None


def has_identity(node):
    return any((node.get(k) or "").strip() for k in ("AXLabel", "AXUniqueId", "AXValue", "title"))


def element_at(tree, x, y):
    """The ancestor chain (outermost first) of the smallest element at (x, y)
    that has a label, id or value; None if there is none."""
    best = []  # (area, chain)

    def walk(node, chain):
        if isinstance(node, list):
            for child in node:
                walk(child, chain)
            return
        if not isinstance(node, dict):
            return
        frame = element_frame(node)
        inside = frame and frame[0] <= x <= frame[0] + frame[2] and frame[1] <= y <= frame[1] + frame[3]
        chain = chain + [node]
        # Walk every child: a container's frame doesn't always hold its children
        # (home screen pages, scroll views), so don't prune on it.
        if inside and has_identity(node) and frame[2] * frame[3] > 0:
            area = frame[2] * frame[3]
            if not best or area <= best[0][0]:
                best[:] = [(area, chain)]
        for child in node.get("children") or []:
            walk(child, chain)

    walk(tree, [])
    return best[0][1] if best else None


def node_name(node):
    kind = node.get("type") or node.get("role_description") or "Element"
    label = (node.get("AXLabel") or node.get("title") or "").strip()
    return '%s "%s"' % (kind, label) if label else kind


def element_report(chain, device, udid):
    """An agent-ready description of the last element in chain."""
    node = chain[-1]
    x, y, w, h = element_frame(node)
    lines = ["iOS simulator element (%s, %s):" % (device, udid), "  " + node_name(node)]
    for key, name in (("AXUniqueId", "id"), ("AXValue", "value"), ("role", "role"), ("help", "hint")):
        value = node.get(key)
        if value not in (None, "", []):
            lines.append("  %s: %s" % (name, value))
    traits = node.get("traits")
    if traits:
        lines.append("  traits: " + ", ".join(str(t) for t in traits))
    if node.get("enabled") is False:
        lines.append("  disabled")
    lines.append("  frame: x=%g y=%g w=%g h=%g (points); centre %g,%g" % (
        round(x, 1), round(y, 1), round(w, 1), round(h, 1), round(x + w / 2, 1), round(y + h / 2, 1)))
    # Named ancestors only, nearest first; unnamed groups say nothing useful.
    parents = []
    for n in reversed(chain[:-1]):
        name = (n.get("AXLabel") or n.get("title") or "").strip() or n.get("AXUniqueId")
        if name and n.get("type") != "Application":
            parents.append('%s "%s"' % (n.get("type") or "Element", name))
    if parents:
        lines.append("  inside: " + " < ".join(parents[:4]))
    if node.get("AXUniqueId"):
        target = "--id %s" % shlex.quote(node["AXUniqueId"])
    elif (node.get("AXLabel") or "").strip():
        target = "--label %s" % shlex.quote(node["AXLabel"])
    else:
        target = "-x %g -y %g" % (round(x + w / 2, 1), round(y + h / 2, 1))
    lines.append("  tap it: sim-view.py act tap %s" % target)
    return "\n".join(lines) + "\n"


def describe(args):
    """A short label for an agent's command, for the status line."""
    opts = parse_opts(args[1:])
    for key in ("--label", "--id", "--value"):
        if key in opts:
            return "%s %s" % (args[0], opts[key])
    if args[0] == "type" and len(args) > 1:
        return "type %r" % args[1][:30]
    if args[0] == "button" and len(args) > 1:
        return "button " + args[1]
    return args[0]


def connect(path, timeout=None):
    """A connected socket to a viewer, or None if nothing listens there."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout if timeout else 2)
    try:
        s.connect(path)
        return s
    except OSError:
        s.close()
        return None


def act(argv):
    """`sim-view.py act [--udid UDID] <axe command>`: run it through the viewer."""
    udid = None
    if argv[:1] == ["--udid"] and len(argv) > 1:
        udid, argv = argv[1], argv[2:]
    udid = udid or parse_opts(argv).get("--udid")
    args = strip_udid(argv)
    if not args:
        sys.exit("usage: sim-view.py act [--udid UDID] <axe command and options>")

    # Find the viewer: the one for this UDID, or the only one running.
    sock = None
    if udid:
        sock = connect(sock_path(udid))
    elif os.path.isdir(SOCK_DIR):
        live = []
        for name in sorted(os.listdir(SOCK_DIR)):
            if name.endswith(".sock"):
                s = connect(os.path.join(SOCK_DIR, name))
                if s:
                    live.append((name[:-5], s))
        if len(live) > 1:
            for _, s in live:
                s.close()
            sys.exit("more than one viewer is running; pass --udid: " + ", ".join(u for u, _ in live))
        if live:
            udid, sock = live[0]

    if sock is None:
        # No viewer: run AXe directly. Only here, before anything was sent, so
        # a command never runs twice.
        if not udid:
            booted = run(["xcrun", "simctl", "list", "devices", "booted", "-j"])
            udids = [d["udid"] for ds in json.loads(booted.stdout or "{}").get("devices", {}).values() for d in ds]
            if len(udids) != 1:
                sys.exit("pass --udid: %d simulators are booted" % len(udids))
            udid = udids[0]
        if not shutil.which("axe"):
            sys.exit("act needs AXe: brew install cameroncooke/axe/axe")
        result = subprocess.run(["axe", "--output", "json"] + args + ["--udid", udid])
        sys.exit(result.returncode)

    sock.settimeout(130)
    sock.sendall((json.dumps({"args": args}) + "\n").encode())
    data = b""
    try:
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    except socket.timeout:
        sys.exit("the viewer didn't answer in time")
    finally:
        sock.close()
    reply = data.decode().strip()
    print(reply)
    try:
        sys.exit(1 if json.loads(reply).get("didError") else 0)
    except ValueError:
        sys.exit(1)


def main():
    if sys.argv[1:2] == ["act"]:
        act(sys.argv[2:])
        return
    p = argparse.ArgumentParser(description="Show an iOS simulator in this terminal pane.")
    p.add_argument("--udid", help="simulator to show (default: the booted iPhone, booting one if needed)")
    p.add_argument("--fps", type=float, help="frames a second at most (default 24 with AXe; simctl manages about 2)")
    p.add_argument("--view-only", action="store_true", help="don't send input, even with AXe installed")
    p.add_argument("--no-stream", action="store_true", help="use PNG screenshots even with AXe (slower)")
    p.add_argument("--lead", type=float, default=0.5, help="seconds an agent's marker shows before its action (default 0.5)")
    args = p.parse_args()
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("sim-view needs a terminal")

    viewer = Viewer(args)
    old = termios.tcgetattr(0)
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
    try:
        tty.setraw(0)
        viewer.loop()
    except (SystemExit, KeyboardInterrupt):
        pass
    finally:
        viewer.cleanup()
        termios.tcsetattr(0, termios.TCSADRAIN, old)
    if viewer.shutdown:
        print("Shutting down %s..." % viewer.device["name"], flush=True)
        result = run(["xcrun", "simctl", "shutdown", viewer.udid])
        if result.returncode != 0:
            sys.exit("couldn't shut down %s: %s" % (viewer.device["name"], result.stderr.strip()))


if __name__ == "__main__":
    main()
