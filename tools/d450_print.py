#!/usr/bin/env python3
"""Direct TSPL test tool for the D450BT — bypasses CUPS entirely.

Sends a test pattern (or an image) straight to the printer's Bluetooth
serial port. Useful for verifying the TSPL protocol before debugging the
CUPS pipeline.

Requires Pillow only for PNG/JPEG mode.
"""
import argparse
import io
import sys

from bt_send import device_args, read_file, send

EOL = b"\r\n"


def build_header(width_mm, height_mm, gap_mm=3, density=8, speed=4):
    if not (4 <= width_mm <= 108 and 4 <= height_mm <= 381 and
            2 <= gap_mm <= 6 and 1 <= density <= 15 and 2 <= speed <= 6):
        raise ValueError("invalid label dimensions, gap, density or speed")
    cmds = [
        f"SIZE {width_mm:.1f} mm,{height_mm:.1f} mm".encode(),
        f"GAP {gap_mm} mm,0 mm".encode(),
        b"DIRECTION 0,0",
        b"REFERENCE 0,0",
        f"DENSITY {density}".encode(),
        f"SPEED {speed}".encode(),
        b"SET RIBBON OFF",
        b"SET TEAR ON",
        b"CLS",
    ]
    return EOL.join(cmds) + EOL


def bitmap_cmd(row_bytes, rows, bits):
    """TSPL BITMAP: mode 0, bit 0 = black."""
    return b"BITMAP 0,0,%d,%d,0," % (row_bytes, rows) + bits + EOL


def text_cmd(text):
    if not 1 <= len(text) <= 128 or any(
            not 32 <= ord(c) <= 126 or c in ('"', chr(92)) for c in text):
        raise ValueError("use 1-128 printable ASCII characters without quotes or backslashes")
    return f'TEXT 20,20,"3",0,2,2,"{text}"'.encode("ascii") + EOL


def image_to_bits(img, width_px, height_px):
    if img.width * img.height > 16_000_000:
        raise ValueError("source image too large")
    ratio = width_px / img.width
    rows = max(1, int(img.height * ratio))
    if rows > height_px:
        raise ValueError("scaled image exceeds label height")
    img = img.resize((width_px, rows))
    img = img.convert("L").convert("1")  # Pillow dithers (Floyd-Steinberg)
    row_bytes = (img.width + 7) // 8
    out = bytearray([0xFF] * row_bytes * img.height)
    px = img.load()
    for y in range(img.height):
        for x in range(img.width):
            if px[x, y] == 0:  # black
                out[y * row_bytes + (x >> 3)] &= ~(0x80 >> (x & 7))
    return bytes(out), row_bytes, img.height


def test_pattern(width_px=400, height_px=240):
    """Border + diagonal + density bars, no dependencies."""
    row_bytes = (width_px + 7) // 8
    out = bytearray([0xFF] * row_bytes * height_px)

    def set_black(x, y):
        if 0 <= x < width_px and 0 <= y < height_px:
            out[y * row_bytes + (x >> 3)] &= ~(0x80 >> (x & 7))

    for x in range(width_px):
        for t in range(3):
            set_black(x, t)
            set_black(x, height_px - 1 - t)
    for y in range(height_px):
        for t in range(3):
            set_black(t, y)
            set_black(width_px - 1 - t, y)
        # diagonal
        x = int(y * width_px / height_px)
        for t in range(3):
            set_black(x + t, y)
    # density bars: 8 bars with increasing dot coverage
    for bar in range(8):
        x0 = 20 + bar * ((width_px - 40) // 8)
        for y in range(20, 60):
            for x in range(x0, x0 + 30):
                if (x + y * (bar + 1)) % 8 < bar + 1:
                    set_black(x, y)
    return bytes(out), row_bytes, height_px


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("image", nargs="?", help="PNG/JPEG to print")
    ap.add_argument("--test", action="store_true", help="print test pattern")
    ap.add_argument("--text", help="print a quick text label using TSPL fonts")
    device_args(ap)
    ap.add_argument("--width", type=float, default=50, help="label width mm")
    ap.add_argument("--height", type=float, default=30, help="label height mm")
    ap.add_argument("--gap", type=float, default=3, help="gap mm")
    ap.add_argument("--density", type=int, default=8)
    ap.add_argument("--speed", type=int, default=4)
    ap.add_argument("--dpi", type=int, choices=[203], default=203)
    args = ap.parse_args()

    if sum((args.text is not None, args.test, args.image is not None)) != 1:
        ap.error("give exactly one image, --test, or --text")
    try:
        payload = build_header(args.width, args.height, args.gap,
                               args.density, args.speed)
        width = round(args.width / 25.4 * args.dpi)
        height = round(args.height / 25.4 * args.dpi)
        if args.text is not None:
            payload += text_cmd(args.text)
        elif args.test:
            bits, stride, rows = test_pattern(width, height)
            payload += bitmap_cmd(stride, rows, bits)
        else:
            from PIL import Image

            data = read_file(args.image, 8_000_000)
            try:
                with Image.open(io.BytesIO(data), formats=["PNG", "JPEG"]) as image:
                    bits, stride, rows = image_to_bits(image, width, height)
            except Image.DecompressionBombError as error:
                raise ValueError("source image too large") from error
            payload += bitmap_cmd(stride, rows, bits)
        send(payload + b"PRINT 1,1" + EOL, args.port, args.model)
    except (ImportError, OSError, ValueError) as error:
        ap.error(str(error))


if __name__ == "__main__":
    sys.exit(main())
