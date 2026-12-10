import asyncio
import struct
import zlib

from xenonmcp.imaging import dds_to_png, dds_to_rgb, downscale


def make_dds(width, height, pixels, masks, alpha_flag=0):
    """Build the same header layout as xbdm.dll's DDS writer (0x453678)."""
    header = bytearray(124)
    struct.pack_into("<4I", header, 0, 124, 0x1007, height, width)
    struct.pack_into("<8I", header, 72, 32, 0x40 | alpha_flag, 0, 32, *masks)
    struct.pack_into("<I", header, 104, 0x1000)
    return b"DDS " + bytes(header) + b"".join(struct.pack("<I", p) for p in pixels)


X8R8G8B8 = (0xFF0000, 0xFF00, 0xFF, 0)
A2B10G10R10 = (0x3FF, 0xFFC00, 0x3FF00000, 0xC0000000)


def test_x8r8g8b8_decodes_to_rgb():
    dds = make_dds(2, 1, [0x00112233, 0xFFAABBCC], X8R8G8B8)
    assert dds_to_rgb(dds) == (2, 1, bytes([0x11, 0x22, 0x33, 0xAA, 0xBB, 0xCC]))


def test_10bit_frame_buffer_scales_to_8bit():
    px = (0x3FF << 0) | (0x200 << 10) | (0x004 << 20)  # R full, G half, B near zero
    assert dds_to_rgb(make_dds(1, 1, [px], A2B10G10R10, alpha_flag=1)) == (1, 1, bytes([0xFF, 0x80, 0x01]))


def test_downscale_keeps_aspect():
    w, h, rgb = downscale(4, 2, bytes(range(24)), 2)
    assert (w, h) == (2, 1) and rgb == bytes([0, 1, 2, 6, 7, 8])


def test_png_is_valid():
    w, h, png = dds_to_png(make_dds(3, 2, [0x00FF0000] * 6, X8R8G8B8))
    assert png.startswith(b"\x89PNG\r\n\x1a\n") and (w, h) == (3, 2)
    ihdr_len = struct.unpack(">I", png[8:12])[0]
    idat_start = 8 + 12 + ihdr_len
    idat_len = struct.unpack(">I", png[idat_start : idat_start + 4])[0]
    raw = zlib.decompress(png[idat_start + 8 : idat_start + 8 + idat_len])
    assert raw == (b"\x00" + b"\xff\x00\x00" * 3) * 2


def test_screenshot_tool_returns_image(monkeypatch, tmp_path):
    import xenonmcp.server as server

    class FakeXbdm:
        def screenshot(self, path):
            with open(path, "wb") as f:
                f.write(make_dds(2, 2, [0x00102030] * 4, X8R8G8B8))

    monkeypatch.setattr(server, "_target", server.Target("devkit"))
    monkeypatch.setattr(server, "_session", lambda: (FakeXbdm(), None))
    out = tmp_path / "shot.png"
    result = asyncio.run(server.mcp.call_tool("screenshot", {"save_path": str(out)}))
    blocks = result if isinstance(result, (list, tuple)) else result.content
    flat = blocks[0] if isinstance(blocks, tuple) else blocks
    kinds = [getattr(b, "type", None) for b in flat]
    assert "image" in kinds
    assert out.read_bytes().startswith(b"\x89PNG")
