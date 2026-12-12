#!/usr/bin/env python3
"""Generate a multi-resolution Windows OpenSciDesk.ico from assets/app-icon-1024.png."""

from __future__ import annotations

import io
import struct
import sys
from pathlib import Path


def build_ico(src_png: Path, dst_ico: Path) -> None:
    try:
        from PIL import Image
    except ImportError:
        png_bytes = src_png.read_bytes()
        if png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError(f"not a valid PNG: {src_png}")
        width, height = struct.unpack(">II", png_bytes[16:24])
        w_byte = 0 if width >= 256 else width
        h_byte = 0 if height >= 256 else height
        header = struct.pack("<HHH", 0, 1, 1)
        entry = struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(png_bytes), 22)
        dst_ico.write_bytes(header + entry + png_bytes)
        return

    sizes = (16, 32, 48, 64, 128, 256)
    base = Image.open(src_png).convert("RGBA")
    frames: list[tuple[int, bytes]] = []
    for size in sizes:
        buf = io.BytesIO()
        base.resize((size, size), Image.LANCZOS).save(buf, format="PNG")
        frames.append((size, buf.getvalue()))

    header = struct.pack("<HHH", 0, 1, len(frames))
    offset = 6 + 16 * len(frames)
    entries = bytearray()
    blobs = bytearray()
    for size, data in frames:
        dim = 0 if size >= 256 else size
        entries.extend(struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset))
        blobs.extend(data)
        offset += len(data)
    dst_ico.write_bytes(header + bytes(entries) + bytes(blobs))


def main() -> int:
    if len(sys.argv) != 3:
        print("usage: make_ico.py <src.png> <dst.ico>", file=sys.stderr)
        return 2
    src, dst = Path(sys.argv[1]), Path(sys.argv[2])
    dst.parent.mkdir(parents=True, exist_ok=True)
    build_ico(src, dst)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
