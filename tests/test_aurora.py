import asyncio
import ftplib
import io
import json
import struct
import urllib.error

import pytest

from xenonmcp.aurora import Aurora, AuroraConfig, AuroraError, NovaClient, bmp_to_rgb


class FakeResp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeNova:
    """Stands in for urlopen: records requests, issues tokens, can expire the first token."""

    def __init__(self, routes, expire_first=False):
        self.routes, self.expire_first, self.calls, self.logins = routes, expire_first, [], 0

    def __call__(self, req, timeout):
        path = req.full_url.split(":9999", 1)[1]
        self.calls.append((req.get_method(), path, req.data, req.get_header("Authorization")))
        if path == "/authenticate":
            self.logins += 1
            return FakeResp(json.dumps({"token": f"t{self.logins}"}).encode())
        if self.expire_first and req.get_header("Authorization") == "Bearer t1":
            raise urllib.error.HTTPError(req.full_url, 401, "expired", {}, None)
        body = self.routes.get(path.split("?")[0])
        if body is None:
            raise urllib.error.HTTPError(req.full_url, 404, "nope", {}, None)
        return FakeResp(body if isinstance(body, bytes) else json.dumps(body).encode())


def client(routes, **kw):
    fake = FakeNova(routes, **kw)
    return Aurora(AuroraConfig("10.0.0.5"), NovaClient(AuroraConfig("10.0.0.5"), opener=fake)), fake


def test_login_then_bearer_and_reauth_on_401():
    a, fake = client({"/title": {"titleid": "0x4D5307E6"}}, expire_first=True)
    assert a.nova.get("/title") == {"titleid": "0x4D5307E6"}
    assert fake.logins == 2
    assert fake.calls[0][2] == b"username=xboxhttp&password=xboxhttp"
    assert fake.calls[-1][3] == "Bearer t2"


def test_status_tolerates_missing_endpoints():
    a, _ = client({"/title": {"titleid": "1"}, "/memory": {"free": 5}})
    out = a.status()
    assert out["title"] == {"titleid": "1"} and out["memory"] == {"free": 5}
    assert "error" in out["smc"]


def test_status_redacts_console_keys():
    a, _ = client({"/system": {"serial": "1", "cpukey": "AA", "dvdkey": "BB", "console": {"type": "Retail"}}})
    sysinfo = a.status()["system"]
    assert sysinfo["cpukey"] == sysinfo["dvdkey"] == "[redacted]" and sysinfo["serial"] == "1"


def test_launch_posts_form():
    a, fake = client({"/title/launch": b""})
    a.launch("Hdd1:\\Games\\X", "default.xex", 0)
    method, path, data, _ = fake.calls[-1]
    assert (method, path) == ("POST", "/title/launch")
    assert data == b"exec=default.xex&path=Hdd1%3A%5CGames%5CX&type=0"


def make_bmp(w, h, pixels_bgr, bpp=24):
    bpp_bytes = bpp // 8
    stride = (w * bpp_bytes + 3) & ~3
    rows = b""
    for y in reversed(range(h)):  # bottom-up
        row = b"".join(bytes(pixels_bgr[y * w + x]) + (b"\xff" if bpp == 32 else b"") for x in range(w))
        rows += row + b"\x00" * (stride - len(row))
    header = b"BM" + struct.pack("<IHHI", 54 + len(rows), 0, 0, 54)
    info = struct.pack("<IiiHHIIiiII", 40, w, h, 1, bpp, 0, len(rows), 0, 0, 0, 0)
    return header + info + rows


@pytest.mark.parametrize("bpp", [24, 32])
def test_bmp_to_rgb(bpp):
    bmp = make_bmp(2, 2, [(3, 2, 1), (6, 5, 4), (9, 8, 7), (12, 11, 10)], bpp)
    assert bmp_to_rgb(bmp) == (2, 2, bytes([1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12]))


def test_screenshot_uses_returned_filename():
    a, fake = client({"/screencapture/meta": {"filename": "cap1.bmp"}, "/image/screencapture": make_bmp(1, 1, [(0, 0, 255)])})
    meta, data = a.screenshot_bmp()
    assert meta["filename"] == "cap1.bmp" and data.startswith(b"BM")
    assert fake.calls[-1][1] == "/image/screencapture?uuid=cap1.bmp"


def test_unreachable_console_is_reported():
    def down(req, timeout):
        raise urllib.error.URLError("timed out")

    a = Aurora(AuroraConfig("10.0.0.9"), NovaClient(AuroraConfig("10.0.0.9"), opener=down))
    with pytest.raises(AuroraError, match="cannot reach"):
        a.nova.get("/title")


def test_xbdm_tools_refused_on_jailbroken_without_plugin(monkeypatch):
    import xenonmcp.server as server

    monkeypatch.setattr(server, "_target", server.Target("10.0.0.5", "jailbroken", "bad_update"))
    with pytest.raises(Exception, match="aurora_"):
        asyncio.run(server.mcp.call_tool("memory_read", {"address": "0x82000000"}))


def test_aurora_tools_refused_on_xdk(monkeypatch):
    import xenonmcp.server as server

    monkeypatch.setattr(server, "_target", server.Target("devkit", "xdk"))
    with pytest.raises(Exception, match="XDK"):
        asyncio.run(server.mcp.call_tool("aurora_status", {}))


def test_console_select_validates_kind():
    import xenonmcp.server as server

    with pytest.raises(Exception, match="kind"):
        asyncio.run(server.mcp.call_tool("console_select", {"name_or_ip": "x", "kind": "retail"}))
    with pytest.raises(Exception, match="only apply"):
        asyncio.run(server.mcp.call_tool("console_select", {"name_or_ip": "x", "variant": "rgh"}))


def test_console_keys_only_with_confirm(monkeypatch):
    import xenonmcp.server as server

    a, _ = client({"/system": {"serial": "1", "consoleid": "2", "cpukey": "AA", "dvdkey": "BB"}})
    monkeypatch.setattr(server, "_target", server.Target("10.0.0.5", "jailbroken", "rgh"))
    monkeypatch.setattr(server, "_aurora_client", lambda: a)
    with pytest.raises(Exception, match="confirm=true"):
        asyncio.run(server.mcp.call_tool("aurora_console_keys", {}))
    res = asyncio.run(server.mcp.call_tool("aurora_console_keys", {"confirm": True}))
    text = res.content[0].text
    assert '"cpukey": "AA"' in text and '"dvdkey": "BB"' in text


class FakeFtp:
    """Stands in for ftplib.FTP; `fail` names the step that raises `error`."""

    fail, error = None, None

    def __init__(self, timeout=None):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def _step(self, name):
        if name == self.fail:
            raise self.error

    def connect(self, *a):
        self._step("connect")

    def login(self, *a):
        self._step("login")

    def sendcmd(self, cmd):
        self._step("sendcmd")
        return "200 ok"


class FakeConn:
    def __init__(self, error=None):
        self.log, self.error = [], error

    def close(self):
        self.log.append("close")

    def send(self, cmd):
        self.log.append(cmd)
        raise self.error


def power(monkeypatch, action, fail=None, error=None, plugin=True, hr=None):
    import xenonmcp.server as server
    from xenonmcp.commands import Commands
    from xenonmcp.protocol import XbdmError
    from xenonmcp.xbdm import XBDM_CONNECTIONLOST

    monkeypatch.setattr(FakeFtp, "fail", fail)
    monkeypatch.setattr(FakeFtp, "error", error)
    monkeypatch.setattr("xenonmcp.aurora.ftplib.FTP", FakeFtp)
    conn = FakeConn(XbdmError(XBDM_CONNECTIONLOST if hr is None else hr, "x", action))
    monkeypatch.setattr(server, "_target", server.Target("10.0.0.5", "jailbroken", "bad_update", plugin))
    monkeypatch.setattr(server, "_aurora", None)
    monkeypatch.setattr(server, "_conn", conn)
    monkeypatch.setattr(server, "_cmds", lambda: Commands(conn.send))
    call = server.mcp.call_tool("aurora_power", {"action": action, "confirm": True})
    return conn, lambda: asyncio.run(call)


def test_power_prefers_aurora(monkeypatch):
    conn, run = power(monkeypatch, "shutdown")
    assert '"aurora"' in str(run().content[0].text)
    assert conn.log == []


@pytest.mark.parametrize("action,cmd", [("shutdown", "shutdown"), ("reboot", "magicboot")])
def test_power_falls_back_to_xbdm_on_a_fresh_connection(monkeypatch, action, cmd):
    conn, run = power(monkeypatch, action, "connect", TimeoutError("timed out"))
    assert '"xbdm"' in str(run().content[0].text)
    assert conn.log == ["close", cmd, "close"]


def test_power_falls_back_when_aurora_refuses(monkeypatch):
    conn, run = power(monkeypatch, "shutdown", "sendcmd", ftplib.error_perm("500 unknown"))
    run()
    assert "shutdown" in conn.log


@pytest.mark.parametrize("kw", [
    dict(action="shutdown", fail="sendcmd", error=EOFError("dropped")),  # may already have taken effect
    dict(action="restart_aurora", fail="connect", error=TimeoutError("timed out")),
    dict(action="shutdown", fail="connect", error=TimeoutError("timed out"), plugin=False),
])
def test_power_does_not_fall_back(monkeypatch, kw):
    conn, run = power(monkeypatch, **kw)
    with pytest.raises(Exception, match="Aurora FTP SITE"):
        run()
    assert conn.log == []


def test_power_reports_xbdm_failure(monkeypatch):
    _, run = power(monkeypatch, "shutdown", "connect", TimeoutError("timed out"), hr=0x82DA0007)
    with pytest.raises(Exception, match="82DA0007"):
        run()
