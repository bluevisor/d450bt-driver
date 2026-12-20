#!/usr/bin/env python3
"""Send reviewed raw printer commands. No protocol or firmware safety checks."""
import argparse
import os
import re
import select
import stat
import sys
import time

MAX_BYTES = 1024 * 1024
MODELS = ("D450BT", "WCZ245BT-experimental")


def device_args(parser):
    parser.add_argument("--port", required=True, help="verified /dev/cu.NAME")
    parser.add_argument("--model", required=True, choices=MODELS,
                        help="Operator identification only. WCZ is untested.")


def read_file(path, limit):
    flags = os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK | os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags), "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError("expected a regular input file")
        data = source.read(limit + 1)
    if len(data) > limit:
        raise ValueError("input file too large")
    return data


def send(payload: bytes, port: str, model: str) -> None:
    if model not in MODELS or not re.fullmatch(r"/dev/cu\.[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", port):
        raise ValueError("expected an explicit model and /dev/cu.NAME")
    if not 0 < len(payload) <= MAX_BYTES:
        raise ValueError("payload must be 1 byte to 1 MiB")
    if model == MODELS[1]:
        print("Experimental WCZ target. Protocol unverified.", file=sys.stderr)
    deadline = time.monotonic() + 180
    fd = os.open(port, os.O_WRONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_NOFOLLOW)
    try:
        if not stat.S_ISCHR(os.fstat(fd).st_mode) or not os.isatty(fd):
            raise ValueError("expected a serial character device")
        sent = 0
        idle = time.monotonic() + 25
        while sent < len(payload):
            remaining = min(deadline, idle) - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timeout after {sent} bytes")
            _, writable, _ = select.select([], [fd], [], min(1, remaining))
            if not writable or time.monotonic() >= min(deadline, idle):
                continue
            try:
                n = os.write(fd, payload[sent:sent + 256])
            except BlockingIOError:
                time.sleep(0.05)
                continue
            if not n:
                raise OSError(f"zero write after {sent} bytes")
            sent += n
            idle = time.monotonic() + 25
            time.sleep(0.03)
        time.sleep(1)  # Best effort only, no delivery confirmation.
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    device_args(parser)
    parser.add_argument("file", nargs="?")
    args = parser.parse_args()
    try:
        if args.file:
            data = read_file(args.file, MAX_BYTES)
        else:
            data = sys.stdin.buffer.read(MAX_BYTES + 1)
        send(data, args.port, args.model)
    except (OSError, ValueError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
