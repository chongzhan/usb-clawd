#!/usr/bin/env python3
"""
USB-Clawd listener.

Wraps the `claude` command in a pseudo-terminal, watches its output for
"waiting for input" patterns, and (optionally) pulses an Arduino-driven
solenoid by writing a byte over a serial port.

Two modes:
  1. Observe mode (no --serial): just logs detections to ~/.clawd_listener.log
     so you can confirm the patterns work before plugging in hardware.
  2. Trigger mode (--serial /dev/cu.xxx): also writes b'1' to the Arduino,
     which fires the solenoid for PULSE_MS.

Usage:
    # Phase 1 — confirm detection works, no hardware required.
    python3 clawd_listener.py
    # ...in another terminal:
    tail -f ~/.clawd_listener.log

    # Phase 3 — wire it up to the Arduino.
    python3 clawd_listener.py --serial /dev/cu.usbserial-XXXX

    # Forward extra args to claude itself, e.g.:
    python3 clawd_listener.py -- --resume

Tune WAIT_PATTERNS / BUSY_PATTERNS at the top of the file after watching the
log for a few real Claude Code sessions — the defaults are starting guesses.
"""

import argparse
import fcntl
import os
import pty
import re
import select
import signal
import struct
import sys
import termios
import time
import tty


# ---------------------------------------------------------------------------
# Pattern config — edit these once you've observed real output.
# ---------------------------------------------------------------------------

# When any of these appear AND we just left the busy state, fire a trigger.
WAIT_PATTERNS = [
    # Claude Code's idle input box border — match rounded OR square corners,
    # tolerate whitespace/other chars between them after ANSI stripping.
    re.compile(r"[╭┌╰└][─\s]{2,}[╮┐╯┘]"),
    re.compile(r"❯\s"),                          # prompt arrow when idle
    re.compile(r">\s*for shortcuts", re.I),      # Claude Code's idle hint line
    # Permission-style prompts (only fire if you haven't approved everything).
    re.compile(r"Do you want to (proceed|continue|allow)", re.I),
    re.compile(r"\b1\.\s*Yes\b"),
    re.compile(r"\(y/n\)|\[y/N\]|\[Y/n\]", re.I),
    re.compile(r"Press .* to (continue|approve|reject)", re.I),
]

# Markers that say "Claude is currently working" — suppresses triggers.
BUSY_PATTERNS = [
    re.compile(r"esc to interrupt", re.I),
    re.compile(r"[⡀-⣿]"),                       # braille spinner
    re.compile(r"✻|✶|✳"),                        # "thinking" sparkle glyphs
    re.compile(r"\d+\s+tokens"),                 # streaming token counter
]

# Cooldown so we never fire twice for the same prompt.
TRIGGER_COOLDOWN_S = 4.0
# How long after the last "busy" sign we still consider Claude busy.
BUSY_GRACE_S = 2.0


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------

LOG_PATH = os.path.expanduser("~/.clawd_listener.log")
ANSI_RE = re.compile(rb"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07]*\x07|\x1b[()=>]")


def strip_ansi(buf: bytes) -> str:
    return ANSI_RE.sub(b"", buf).decode("utf-8", errors="replace")


class Logger:
    def __init__(self, path):
        self.f = open(path, "a", buffering=1)

    def __call__(self, msg):
        self.f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")


class Detector:
    def __init__(self, on_trigger, log, dump_path=None):
        self.on_trigger = on_trigger
        self.log = log
        self.last_trigger_at = 0.0
        self.last_busy_at = 0.0
        self.buffer = ""
        self.was_busy = False
        self.is_busy = False
        self.bytes_seen = 0
        self.last_heartbeat = time.monotonic()
        self.dump_file = open(dump_path, "w", buffering=1) if dump_path else None

    def feed(self, chunk: str):
        if not chunk:
            return

        self.bytes_seen += len(chunk)
        if self.dump_file:
            self.dump_file.write(chunk)

        # Heartbeat every 5s so you can confirm the wrapper is reading output.
        now = time.monotonic()
        if now - self.last_heartbeat > 5.0:
            self.log(f"[FEED] {self.bytes_seen} bytes seen since start")
            self.last_heartbeat = now

        self.buffer = (self.buffer + chunk)[-8192:]

        for pat in BUSY_PATTERNS:
            if pat.search(chunk):
                if not self.is_busy:
                    self.log(f"[BUSY] entered (matched {pat.pattern!r})")
                    self.is_busy = True
                self.last_busy_at = now
                self.was_busy = True
                return

        currently_busy = (now - self.last_busy_at) < BUSY_GRACE_S
        if not currently_busy and self.is_busy:
            self.log("[IDLE] busy state expired")
            self.is_busy = False

        if currently_busy:
            return

        if not self.was_busy:
            return

        for pat in WAIT_PATTERNS:
            if pat.search(self.buffer):
                if now - self.last_trigger_at >= TRIGGER_COOLDOWN_S:
                    self.last_trigger_at = now
                    self.was_busy = False
                    self.on_trigger(pat.pattern)
                self.buffer = ""
                return


def make_trigger(serial_port, log):
    if not serial_port:
        def trigger(reason):
            log(f"[DETECT] would pulse — matched: {reason!r}")
        return trigger

    import serial  # pyserial — `pip install pyserial`
    log(f"[INIT] opening serial {serial_port} @ 9600")
    ser = serial.Serial(serial_port, 9600, timeout=1)
    time.sleep(2.0)  # Arduino auto-resets when serial opens; wait for it
    log("[INIT] serial open")

    def trigger(reason):
        log(f"[TRIGGER] pulse — matched: {reason!r}")
        try:
            ser.write(b"1")
            ser.flush()
        except Exception as e:
            log(f"[ERROR] serial write failed: {e}")
    return trigger


def sync_winsize(master_fd):
    try:
        rows, cols = struct.unpack(
            "hh", fcntl.ioctl(sys.stdin, termios.TIOCGWINSZ, b"\0" * 4)
        )
        fcntl.ioctl(master_fd, termios.TIOCSWINSZ,
                    struct.pack("HHHH", rows, cols, 0, 0))
    except Exception:
        pass


def run(claude_argv, serial_port, dump_path=None):
    log = Logger(LOG_PATH)
    log(f"[START] wrapping: {' '.join(claude_argv)} | serial={serial_port} | dump={dump_path}")
    trigger = make_trigger(serial_port, log)
    detector = Detector(on_trigger=trigger, log=log, dump_path=dump_path)

    pid, master_fd = pty.fork()
    if pid == 0:
        # child: become claude
        try:
            os.execvp(claude_argv[0], claude_argv)
        except FileNotFoundError:
            sys.stderr.write(f"clawd: command not found: {claude_argv[0]}\n")
            os._exit(127)

    sync_winsize(master_fd)
    signal.signal(signal.SIGWINCH, lambda *_: sync_winsize(master_fd))

    # Put parent stdin in raw mode so keystrokes pass through cleanly.
    old_attrs = None
    try:
        old_attrs = termios.tcgetattr(sys.stdin)
        tty.setraw(sys.stdin.fileno())
    except Exception:
        pass

    try:
        while True:
            try:
                rfds, _, _ = select.select([master_fd, sys.stdin], [], [])
            except (OSError, KeyboardInterrupt):
                break

            if master_fd in rfds:
                try:
                    data = os.read(master_fd, 4096)
                except OSError:
                    break
                if not data:
                    break
                # forward verbatim to user's terminal
                os.write(sys.stdout.fileno(), data)
                # then strip ANSI and feed detector
                detector.feed(strip_ansi(data))

            if sys.stdin in rfds:
                try:
                    data = os.read(sys.stdin.fileno(), 4096)
                except OSError:
                    break
                if not data:
                    break
                os.write(master_fd, data)
    finally:
        if old_attrs is not None:
            termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_attrs)
        try:
            os.close(master_fd)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
        log("[END] child exited")


def main():
    p = argparse.ArgumentParser(
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=__doc__,
    )
    p.add_argument("--serial", default=None,
                   help="Arduino serial port (e.g. /dev/cu.usbserial-XXXX). "
                        "Omit for observe-only mode.")
    p.add_argument("--cmd", default="claude",
                   help="Command to wrap (default: claude)")
    p.add_argument("--dump", default=None,
                   help="Dump every (ANSI-stripped) chunk we read to this file. "
                        "Use for diagnosing why patterns aren't matching.")
    p.add_argument("rest", nargs=argparse.REMAINDER,
                   help="Args after -- are forwarded to the wrapped command")
    args = p.parse_args()

    extra = args.rest
    if extra and extra[0] == "--":
        extra = extra[1:]
    run([args.cmd, *extra], args.serial, dump_path=args.dump)


if __name__ == "__main__":
    main()
