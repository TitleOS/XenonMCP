"""Turn the DDS file that ``DmScreenShot`` writes into a PNG, using only the standard library.

For any file name not ending in ``.bmp``, xbdm.dll's ``DmScreenShot`` untiles the frame buffer
and writes an uncompressed 32 bpp DDS (see docs/REVERSING.md §7). It uses X8R8G8B8 for 8-bit
frame buffers and A2B10G10R10 for the 10-bit ones, and the channel masks in the header say
which. BMP output fails for the 10-bit formats, which is why we always ask for DDS.
"""

from __future__ import annotations

import struct
import zlib

DDS_MAGIC = b"DDS "


def _shift_and_width(mask: int) -> tuple[int, int]:
    if mask == 0:
        return 0, 0
    shift = (mask & -mask).bit_length() - 1
    return shift, (mask >> shift).bit_length()


def dds_to_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Decode an uncompressed 32 bpp DDS to (width, height, packed RGB8 bytes)."""
    if data[:4] != DDS_MAGIC or len(data) < 128:
        raise ValueError("not a DDS file")
    size, _flags, height, width = struct.unpack_from("<4I", data, 4)
    if size != 124:
        raise ValueError("unexpected DDS header size")
    pf_size, pf_flags, fourcc, bits, rmask, gmask, bmask, _amask = struct.unpack_from("<8I", data, 76)
    if pf_size != 32 or fourcc != 0 or bits != 32:
        raise ValueError("only uncompressed 32 bpp DDS is supported")
    pixels = data[128 : 128 + width * height * 4]
    if len(pixels) < width * height * 4:
        raise ValueError("DDS pixel data is truncated")

    if (rmask, gmask, bmask) == (0xFF0000, 0xFF00, 0xFF):  # X8R8G8B8: bytes are B, G, R, X
        rgb = bytearray(width * height * 3)
        rgb[0::3] = pixels[2::4]
        rgb[1::3] = pixels[1::4]
        rgb[2::3] = pixels[0::4]
        return width, height, bytes(rgb)

    # General path (e.g. A2B10G10R10): scale each masked channel down to 8 bits.
    chans = [_shift_and_width(m) for m in (rmask, gmask, bmask)]
    rgb = bytearray(width * height * 3)
    o = 0
    for (px,) in struct.iter_unpack("<I", pixels):
        for shift, w in chans:
            rgb[o] = ((px >> shift) & ((1 << w) - 1)) >> (w - 8) if w >= 8 else 0
            o += 1
    return width, height, bytes(rgb)


def downscale(width: int, height: int, rgb: bytes, max_width: int) -> tuple[int, int, bytes]:
    """Nearest-neighbour shrink so width <= max_width; aspect ratio kept."""
    if max_width <= 0 or width <= max_width:
        return width, height, rgb
    nw = max_width
    nh = max(1, round(height * nw / width))
    out = bytearray(nw * nh * 3)
    xs = [(x * width // nw) * 3 for x in range(nw)]
    o = 0
    for y in range(nh):
        row = (y * height // nh) * width * 3
        for sx in xs:
            out[o : o + 3] = rgb[row + sx : row + sx + 3]
            o += 3
    return nw, nh, bytes(out)


def png_encode(width: int, height: int, rgb: bytes) -> bytes:
    stride = width * 3
    raw = b"".join(b"\x00" + rgb[y * stride : (y + 1) * stride] for y in range(height))

    def chunk(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b"")


def dds_to_png(data: bytes, max_width: int = 0) -> tuple[int, int, bytes]:
    w, h, rgb = dds_to_rgb(data)
    w, h, rgb = downscale(w, h, rgb, max_width)
    return w, h, png_encode(w, h, rgb)
