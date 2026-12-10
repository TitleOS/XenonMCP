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


def default_dll_path() -> Path:
    env = os.environ.get("XENONMCP_XBDM_DLL")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "xbdm.dll"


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
