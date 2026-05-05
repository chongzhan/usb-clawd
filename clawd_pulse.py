#!/usr/bin/env python3
"""
Tiny client invoked by Claude Code's Notification / Stop hooks.

Forks into the background immediately so the hook returns in <50ms (Claude
isn't blocked). The forked child opens the serial port, waits for the
Arduino's auto-reset to settle, sends one byte, and exits.

Usage (via settings.json hooks):
    python3 clawd_pulse.py --kind=single   # Stop hook  → solenoid taps once
    python3 clawd_pulse.py --kind=triple   # Notification hook → 3 taps
"""
import argparse
import fcntl
import glob
import json
import os
import sys
import time

LOG_PATH = os.path.expanduser("~/.clawd_listener.log")
LOCK_PATH = "/tmp/clawd_pulse.lock"
ARDUINO_RESET_S = 1.8       # CH340 boards auto-reset on serial open
SERIAL_BAUD = 9600

# Notification subtypes that should NOT fire the triple pulse — they're either
# noise (idle nags, login confirmations) or already-resolved follow-ups.
TRIPLE_SKIP_NOTIF_TYPES = {
    "idle_prompt",            # "you've been idle, come back"
    "auth_success",           # login confirmation
    "elicitation_complete",   # AskUserQuestion already answered
    "elicitation_response",   # ditto
}


def log(msg: str) -> None:
    try:
        with open(LOG_PATH, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def find_arduino_port():
    for pattern in (
        "/dev/cu.usbmodem*",        # XIAO ESP32-C3 (built-in USB-serial)
        "/dev/cu.usbserial-*",      # Arduino Nano (CH340)
        "/dev/cu.wchusbserial*",    # CH340 clone variants
        "/dev/cu.SLAB_*",           # CP210x
    ):
        matches = glob.glob(pattern)
        if matches:
            return matches[0]
    return None


def send_byte(byte_to_send: bytes) -> bool:
    port = find_arduino_port()
    if not port:
        log("[PULSE] no Arduino port found")
        return False
    try:
        import serial
    except ImportError:
        log("[PULSE] pyserial missing — run: pip3 install pyserial")
        return False

    for attempt in (1, 2):
        try:
            with serial.Serial(port, SERIAL_BAUD, timeout=2) as ser:
                time.sleep(ARDUINO_RESET_S)
                ser.write(byte_to_send)
                ser.flush()
            log(f"[PULSE] sent {byte_to_send!r} via {port}")
            return True
        except Exception as e:
            log(f"[PULSE] attempt {attempt} on {port} failed: {e}")
            time.sleep(0.5)
    return False


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--kind", choices=["single", "triple"], required=True)
    args = p.parse_args()

    # Read the hook payload (Claude Code passes it as JSON on stdin) BEFORE
    # forking, so we can decide whether this event is worth a pulse at all.
    payload = {}
    try:
        if not sys.stdin.isatty():
            raw = sys.stdin.read()
            if raw and raw.strip():
                payload = json.loads(raw)
    except Exception:
        pass

    notif_type = payload.get("notification_type", "")

    # Filter out noisy Notification subtypes (idle nags, login OKs, etc.).
    if args.kind == "triple" and notif_type in TRIPLE_SKIP_NOTIF_TYPES:
        log(f"[PULSE] triple skipped — notif_type={notif_type!r}")
        return

    # Detach: parent exits in milliseconds so the hook doesn't block Claude.
    if os.fork() != 0:
        os._exit(0)
    os.setsid()
    try:
        sys.stdin.close()
    except Exception:
        pass

    # Serialize concurrent calls. For single (Stop) we drop if busy — the
    # earlier pulse already grabbed attention. For triple (Notification) we
    # always wait, since those are higher-priority alerts.
    lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        if args.kind == "single":
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                log("[PULSE] single dropped (another pulse in flight)")
                return
        else:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)

        byte_to_send = b"1" if args.kind == "single" else b"3"
        log(f"[PULSE] kind={args.kind} notif_type={notif_type!r}")
        send_byte(byte_to_send)
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except Exception:
            pass


if __name__ == "__main__":
    main()
