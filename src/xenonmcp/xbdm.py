"""ctypes binding to xbdm.dll and a thread-safe text-command connection.

Only the connection-level exports are used: the server speaks XBDM's text protocol over its own
connection, the same way the DLL's undocumented exports do internally (see docs/REVERSING.md).
File transfer uses ``DmSendFileA`` / ``DmReceiveFileA`` because they handle the binary framing.
"""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from ctypes import POINTER, byref, c_char_p, c_int, c_long, c_uint32, c_void_p
from pathlib import Path

from .protocol import (
    XBDM_BINRESPONSE,
    XBDM_CONNECTIONLOST,
    XBDM_MULTIRESPONSE,
    XBDM_READYFORBIN,
    Response,
    XbdmError,
    is_read_only,
    strip_status_prefix,
)

STATUS_BUF = 512
LINE_BUF = 4096
MAX_LINES = 100_000


XDK_DEFAULT = Path(r"C:\Program Files (x86)\Microsoft Xbox 360 SDK")


def dll_candidates() -> list[Path]:
    """Where to look for the x64 xbdm.dll, most specific first.

    1. XENONMCP_XBDM_DLL, if set (used as is, even if missing, so a typo is reported rather than hidden).
    2. The repository root, when running from a checkout or an editable install.
    3. The current directory (a non-editable install run from the checkout, as CI does).
    4. The XDK's own copy: %XEDK%\bin\x64, then the default XDK install folder.
    The wheel does not ship the DLL (it is Microsoft's), so an installed copy needs 2-4 or the variable.
    """
    env = os.environ.get("XENONMCP_XBDM_DLL")
    if env:
        return [Path(env)]
    out = [Path(__file__).resolve().parents[2] / "xbdm.dll", Path.cwd() / "xbdm.dll"]
    xedk = os.environ.get("XEDK")
    if xedk:
        out.append(Path(xedk) / "bin" / "x64" / "xbdm.dll")
    out.append(XDK_DEFAULT / "bin" / "x64" / "xbdm.dll")
    return list(dict.fromkeys(out))


def default_dll_path() -> Path:
    candidates = dll_candidates()
    for p in candidates:
        if p.is_file():
            return p
    tried = "\n  ".join(str(p) for p in candidates)
    raise FileNotFoundError(f"xbdm.dll not found; set XENONMCP_XBDM_DLL. Looked in:\n  {tried}")


class Xbdm:
    """Thin wrapper over the DLL. One instance per process; xbdm keeps the target name globally."""

    def __init__(self, dll_path: Path | None = None):
        if sys.platform != "win32" or ctypes.sizeof(c_void_p) != 8:
            raise RuntimeError("xbdm.dll (x64) needs 64-bit Python on Windows")
        self.path = Path(dll_path or default_dll_path())
        self.dll = ctypes.WinDLL(str(self.path))
        d = self.dll
        hr = c_long
        sig = {
            "DmSetXboxNameNoRegister": [c_char_p],
            "DmGetXboxName": [c_char_p, POINTER(c_uint32)],
            "DmSetConnectionTimeout": [c_uint32, c_uint32],
            "DmOpenConnection": [POINTER(c_void_p)],
            "DmCloseConnection": [c_void_p],
            "DmSendCommand": [c_void_p, c_char_p, c_char_p, POINTER(c_uint32)],
            "DmReceiveSocketLine": [c_void_p, c_char_p, POINTER(c_uint32)],
            "DmReceiveStatusResponse": [c_void_p, c_char_p, POINTER(c_uint32)],
            "DmTranslateErrorA": [c_long, c_char_p, c_int],
            "DmSendFileA": [c_char_p, c_char_p],
            "DmReceiveFileA": [c_char_p, c_char_p],
            "DmScreenShot": [c_char_p],
            "DmSendBinary": [c_void_p, c_char_p, c_uint32],
        }
        for name, args in sig.items():
            fn = getattr(d, name)
            fn.argtypes = args
            fn.restype = hr

    def translate(self, hr: int) -> str:
        buf = ctypes.create_string_buffer(512)
        signed = hr - (1 << 32) if hr & 0x80000000 else hr
        if self.dll.DmTranslateErrorA(signed, buf, len(buf)) < 0 or not buf.value:
            return "unknown XBDM error"
        return buf.value.decode("ascii", "replace").strip()

    def check(self, hr: int, command: str | None = None) -> int:
        hr &= 0xFFFFFFFF
        if hr & 0x80000000:
            raise XbdmError(hr, self.translate(hr), command)
        return hr

    def set_target(self, name: str) -> None:
        self.check(self.dll.DmSetXboxNameNoRegister(name.encode("ascii")), "select console")

    def get_target(self) -> str:
        buf = ctypes.create_string_buffer(256)
        n = c_uint32(len(buf))
        self.check(self.dll.DmGetXboxName(buf, byref(n)), "get console name")
        return buf.value.decode("ascii", "replace")

    def set_timeouts(self, connect_ms: int, conversation_ms: int) -> None:
        self.check(self.dll.DmSetConnectionTimeout(connect_ms, conversation_ms))

    def send_file(self, local: str, remote: str) -> None:
        self.check(self.dll.DmSendFileA(local.encode("mbcs"), remote.encode("ascii")), "sendfile")

    def receive_file(self, local: str, remote: str) -> None:
        self.check(self.dll.DmReceiveFileA(local.encode("mbcs"), remote.encode("ascii")), "getfile")


    def screenshot(self, local: str) -> None:
        """Capture the frame buffer to a local file. A name not ending in .bmp gets an untiled 32 bpp DDS."""
        self.check(self.dll.DmScreenShot(local.encode("mbcs")), "screenshot")


class Connection:
    """A private XBDM connection, opened lazily and reopened once if the console dropped it."""

    def __init__(self, xbdm: Xbdm):
        self.x = xbdm
        self._h = c_void_p()
        self._lock = threading.RLock()

    def close(self) -> None:
        with self._lock:
            if self._h:
                self.x.dll.DmCloseConnection(self._h)
                self._h = c_void_p()

    def _ensure(self) -> None:
        if not self._h:
            self.x.check(self.x.dll.DmOpenConnection(byref(self._h)), "connect")

    def send(self, command: str) -> Response:
        """Send one text command and collect its status line and any multiline body."""
        with self._lock:
            for attempt in (0, 1):
                self._ensure()
                try:
                    return self._send_once(command)
                except XbdmError as e:
                    if e.hr == XBDM_CONNECTIONLOST:
                        self.close()
                    # Only resend commands that cannot have taken effect twice.
                    if e.hr == XBDM_CONNECTIONLOST and attempt == 0 and is_read_only(command):
                        continue
                    raise
            raise AssertionError("unreachable")

    def send_binary(self, command: str, payloads: list[bytes]) -> Response:
        """Send a command that answers 204 (ready for binary), stream the payloads, return the final status.

        Never resent: these commands change state.
        """
        with self._lock:
            self._ensure()
            buf = ctypes.create_string_buffer(STATUS_BUF)
            n = c_uint32(len(buf))
            hr = self.x.dll.DmSendCommand(self._h, command.encode("ascii"), buf, byref(n)) & 0xFFFFFFFF
            if hr & 0x80000000:
                if hr == XBDM_CONNECTIONLOST:
                    self.close()
                raise XbdmError(hr, self.x.translate(hr), command)
            if hr != XBDM_READYFORBIN:
                self.close()
                raise XbdmError(hr, "console did not ask for binary data", command)
            try:
                for p in payloads:
                    self.x.check(self.x.dll.DmSendBinary(self._h, p, len(p)), command)
                n = c_uint32(len(buf))
                hr = self.x.check(self.x.dll.DmReceiveStatusResponse(self._h, buf, byref(n)), command)
            except XbdmError:
                self.close()  # stream state is unknown after a failed transfer
                raise
            return Response(hr, strip_status_prefix(buf.value.decode("ascii", "replace")))

    def _send_once(self, command: str) -> Response:
        buf = ctypes.create_string_buffer(STATUS_BUF)
        n = c_uint32(len(buf))
        hr = self.x.dll.DmSendCommand(self._h, command.encode("ascii"), buf, byref(n)) & 0xFFFFFFFF
        text = strip_status_prefix(buf.value.decode("ascii", "replace"))
        if hr & 0x80000000:
            detail = self.x.translate(hr)
            if "unknown command" in text.lower():
                detail = (f"this console's XBDM does not support '{command.split()[0]}' "
                          "(older XBDM build, common on jailbroken consoles)")
            elif text and text.lower() not in detail.lower():
                detail = f"{detail}; console said: {text}"
            raise XbdmError(hr, detail, command)
        resp = Response(hr, text)
        if hr == XBDM_MULTIRESPONSE:
            line = ctypes.create_string_buffer(LINE_BUF)
            while len(resp.lines) < MAX_LINES:
                ln = c_uint32(len(line))
                self.x.check(self.x.dll.DmReceiveSocketLine(self._h, line, byref(ln)), command)
                s = line.value.decode("ascii", "replace")
                if s == ".":
                    break
                resp.lines.append(s)
        elif hr in (XBDM_BINRESPONSE, XBDM_READYFORBIN):
            # This layer does not speak binary framing; drop the connection so it cannot desync.
            self.close()
            raise XbdmError(hr, "command uses a binary transfer, which the text tools do not support", command)
        return resp
