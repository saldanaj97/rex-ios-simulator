#!/usr/bin/env python3
"""Show an iOS simulator's screen in a terminal pane, live.

Needs only Xcode: frames come from `xcrun simctl io screenshot` (about 2 a
second, view only). When AXe (https://github.com/cameroncooke/AXe) is on PATH,
frames come from `axe serve` instead (about 10 a second), and clicks, drags,
the scroll wheel and typing in the pane reach the simulator.

Frames are drawn with the Kitty graphics protocol, as PNG files the terminal
reads from disk, so the terminal must run on this Mac.

Usage: sim-view.py [--udid UDID] [--fps N] [--view-only]
Keys: ctrl+q quits, ctrl+x shuts the simulator down and quits, ctrl+o presses
Home, ctrl+r redraws. With AXe, every other key goes to the simulator.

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
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty

IMAGE_ID = 7031  # Kitty image id for every frame; replaced in place.
TAP_SLOP = 8.0  # points a press may move and still count as a tap
LONG_PRESS = 0.5  # seconds held before a still press becomes a long press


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

    def call(self, *args):
        with self.lock:
            self.proc.stdin.write(" ".join(shlex.quote(str(a)) for a in args) + "\n")
            self.proc.stdin.flush()
            line = self.proc.stdout.readline()
        if not line:
            raise RuntimeError("axe serve exited")
        reply = json.loads(line)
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
    """Captures each frame to a new file, keeping the last few; `latest` names the newest."""

    def __init__(self, udid, axe, fps, tmp):
        super().__init__(daemon=True)
        self.udid, self.axe, self.tmp = udid, axe, tmp
        self.interval = 1.0 / fps
        self.latest = None  # (path, width, height, sequence)
        self.error = None
        self.stop = threading.Event()
        self.ready = threading.Event()  # set when a new frame lands
        self.seq = 0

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
            # A new name for every frame: a terminal may cache an image by its
            # path and never read the file again.
            path = os.path.join(self.tmp, "frame%d.png" % self.seq)
            try:
                self.grab(path)
                w, h = png_size(path)
                self.latest = (path, w, h, self.seq)
                self.error = None
                self.seq += 1
                self.ready.set()
                old = os.path.join(self.tmp, "frame%d.png" % (self.seq - 4))
                if os.path.exists(old):
                    os.remove(old)
            except Exception as e:  # keep trying; the simulator may be rebooting
                self.error = str(e)
                self.ready.set()
                self.stop.wait(1)
            self.stop.wait(max(0, self.interval - (time.time() - start)))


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
        fps = args.fps or (10 if self.axe else 2)
        self.capture = Capture(self.udid, self.axe, fps, self.tmp)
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

    def close_axe(self):
        for a in (self.axe, self.input_axe):
            if a:
                a.close()
        self.axe = self.input_axe = None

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
        if not (0 <= fx <= 1 and 0 <= fy <= 1):
            return None
        return fx * self.points[0], fy * self.points[1]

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
        keys = "^Q quit  ^X shut down  ^O home  ^R redraw"
        msg = self.message if time.time() < self.message_until else ""
        if self.capture.error:
            msg = "capture failed: " + self.capture.error
        text = "  ".join(p for p in (name, mode, keys, msg or self.udid) if p)
        out("\x1b[%d;1H\x1b[2K\x1b[7m %s\x1b[0m" % (rows, text[: max(0, cols - 2)]))

    def draw(self):
        frame = self.capture.latest
        if not frame:
            out("\x1b[H\x1b[2KWaiting for the first frame from %s..." % self.device["name"])
            return
        path, iw, ih, seq = frame
        self.read_points(iw, ih)
        box, rows, cols = self.layout(iw, ih)
        if box != self.box or self.dirty:
            out("\x1b[2J")
            self.box = box
        col, row, c, r = box
        out("\x1b[%d;%dH" % (row + 1, col + 1))
        kitty(
            "a=T,t=f,f=100,i=%d,p=1,c=%d,r=%d,C=1,z=-1" % (IMAGE_ID, c, r),
            base64.b64encode(path.encode()).decode(),
        )
        self.awaiting = time.time()
        self.drawn_seq = seq
        log("draw", seq, iw, ih, box, self.cell, "pixel_mouse" if self.pixel_mouse else "")
        self.rows_cols = (rows, cols)
        self.status(rows, cols)
        self.dirty = False
        self.status_dirty = False

    # ---------------------------------------------------------- input

    def send(self, *args):
        log("send", *args)
        if self.input_axe:
            self.queue.put(args)

    def input_worker(self):
        """Sends input to the simulator one command at a time, in order."""
        while True:
            args = self.queue.get()
            if args is None or not self.input_axe:
                return
            try:
                self.input_axe.call(*args)
            except Exception as e:
                self.note("%s failed: %s" % (args[0], e))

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
        if abs(ex - sx) <= TAP_SLOP and abs(ey - sy) <= TAP_SLOP:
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

    # ---------------------------------------------------------- main loop

    def loop(self):
        fd = 0
        self.capture.start()
        threading.Thread(target=self.input_worker, daemon=True).start()
        out("\x1b[?1049h\x1b[?25l\x1b[2J")
        if self.input_axe:
            out("\x1b[?1000h\x1b[?1002h\x1b[?1006h\x1b[?1016$p")
        resized = []
        signal.signal(signal.SIGWINCH, lambda *_: resized.append(1))
        esc_since = 0.0
        while True:
            if resized:
                resized.clear()
                self.dirty = True
            frame = self.capture.latest
            # Draw a new frame once the terminal has answered the last one
            # (or hasn't within a second).
            waiting = self.awaiting and time.time() - self.awaiting < 1.0
            if not waiting and ((frame and frame[3] != self.drawn_seq) or self.dirty):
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
        self.capture.stop.set()
        self.queue.put(None)
        out("\x1b[?1016l\x1b[?1006l\x1b[?1002l\x1b[?1000l")
        kitty("a=d,d=I,i=%d,q=2" % IMAGE_ID)
        out("\x1b[?25h\x1b[?1049l")
        self.close_axe()
        shutil.rmtree(self.tmp, ignore_errors=True)


def main():
    p = argparse.ArgumentParser(description="Show an iOS simulator in this terminal pane.")
    p.add_argument("--udid", help="simulator to show (default: the booted iPhone, booting one if needed)")
    p.add_argument("--fps", type=float, help="frames a second (default 10 with AXe; simctl manages about 2)")
    p.add_argument("--view-only", action="store_true", help="don't send input, even with AXe installed")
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
