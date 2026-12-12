"""High-level operations built from XBDM text commands.

Every method formats a command string taken from xbdm.dll's own command table (see
docs/REVERSING.md), sends it, and turns the reply into plain Python data. ``send`` is any callable
that takes a command string and returns a :class:`~xenonmcp.protocol.Response`, so this layer can
be tested without a console.
"""

from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from typing import Callable

from .protocol import (
    XBDM_CONNECTIONLOST,
    Response,
    XbdmError,
    is_read_only,
    decode_getmem_lines,
    filetime_to_unix,
    hi_lo,
    quote,
    unix_to_filetime,
)

Send = Callable[[str], Response]

MAX_MEMORY_READ = 0x4000
MAX_MEMORY_WRITE = 0x1000
SETMEM_CHUNK = 0x80  # xbdm.dll's own DmSetMemory sends at most 128 bytes per setmem command


def addr(value: int | str) -> int:
    """Accept ``0x...`` strings, decimal strings or ints; return a 32-bit address."""
    n = int(value, 0) if isinstance(value, str) else int(value)
    if not 0 <= n <= 0xFFFFFFFF:
        raise ValueError(f"address 0x{n:X} is outside the 32-bit console address space")
    return n


def _number(s: str) -> int:
    """Thread IDs etc. come back as hex or as *signed* decimal (e.g. -83886072 for 0xFB000008)."""
    s = s.strip()
    return (int(s, 16) if s.lower().startswith("0x") else int(s, 10)) & 0xFFFFFFFF


ADDRESS_KEYS = {"base", "pdata", "start", "tlsbase", "limit", "nameaddr", "phys", "addr", "protect", "stackbase",
                "thread_id", "check"}


def hexify(d: dict) -> dict:
    """Show address-like fields as 0x%08x strings, which is how people read Xbox 360 addresses."""
    return {k: (f"0x{v & 0xFFFFFFFF:08x}" if k in ADDRESS_KEYS and isinstance(v, int) and not isinstance(v, bool) else v)
            for k, v in d.items()}


def ipv4(n: int) -> str:
    return ".".join(str((n >> s) & 0xFF) for s in (24, 16, 8, 0))


def _iso(ft: int | None) -> str | None:
    if not ft:
        return None
    return datetime.fromtimestamp(filetime_to_unix(ft), tz=timezone.utc).isoformat()


class Commands:
    def __init__(self, send: Send):
        self.send = send

    # ---- console -------------------------------------------------------------------------

    def info(self) -> dict:
        """Gather identity and state; a failing field is reported instead of aborting."""
        out: dict = {}
        for key, cmd, parse in [
            ("name", "dbgname", lambda r: r.text),
            ("console_type", "consoletype", lambda r: r.text),
            ("features", "consolefeatures", lambda r: r.text),
            ("system_info", "systeminfo", lambda r: r.merged()),
            ("xbdm_version", "dmversion", lambda r: r.text),
            ("pid", "getpid", lambda r: r.merged().get("pid")),
            ("running_title", "xbeinfo running", lambda r: r.merged()),
        ]:
            try:
                out[key] = parse(self.send(cmd))
            except Exception as e:  # noqa: BLE001 - report per-field failures to the caller
                out[key] = {"error": str(e)}
        try:
            out["system_time_utc"] = self.system_time()
        except Exception as e:  # noqa: BLE001
            out["system_time_utc"] = {"error": str(e)}
        return out

    def system_time(self) -> str | None:
        d = self.send("systime").merged()
        return _iso(hi_lo(d, "high", "low"))

    def sync_time_from_host(self) -> str | None:
        ft = unix_to_filetime(time.time())
        self.send(f"setsystime clockhi=0x{ft >> 32:08x} clocklo=0x{ft & 0xFFFFFFFF:08x}")
        return self.system_time()

    def reboot(self, title: str | None, directory: str | None, cold: bool, wait: bool, stop: bool) -> str:
        flags = (" STOP" if stop else (" WAIT" if wait else "")) + (" COLD" if cold else "")
        if title is None:
            cmd = f"magicboot{flags}"
        elif directory:
            cmd = f"magicboot title={quote(title)} directory={quote(directory)}{flags}"
        else:
            cmd = f"magicboot title={quote(title)}{flags}"
        try:
            return self.send(cmd).text
        except XbdmError as e:
            if e.hr == XBDM_CONNECTIONLOST:  # the console dropped the link because it is rebooting
                return "rebooting (connection closed by console)"
            raise

    def shutdown(self) -> str:
        """Power off. Only community XBDM builds for jailbroken consoles have this command."""
        try:
            return self.send("shutdown").text
        except XbdmError as e:
            if e.hr == XBDM_CONNECTIONLOST:  # the console dropped the link because it is powering off
                return "shutting down (connection closed by console)"
            raise

    def net_addresses(self) -> dict:
        out: dict = {}
        for key, cmd in [("debug", "getnetaddrs"), ("alt", "altaddr")]:
            try:
                r = self.send(cmd)
                d = r.merged()
                if isinstance(d.get("addr"), int):
                    d["addr"] = ipv4(d["addr"])
                out[key] = d or r.text
            except Exception as e:  # noqa: BLE001
                out[key] = {"error": str(e)}
        return out

    # ---- execution -----------------------------------------------------------------------

    def stop(self) -> str:
        return self.send("stop").text

    def go(self) -> str:
        return self.send("go").text

    def threads(self, detail: bool = True) -> list[dict]:
        ids = [_number(l) for l in self.send("threads").lines if l.strip()]
        out = []
        for tid in ids:
            entry: dict = {"thread_id": tid}
            if detail:
                try:
                    entry.update(self.send(f"threadinfo thread=0x{tid:08x}").merged())
                except Exception as e:  # noqa: BLE001
                    entry["error"] = str(e)
            out.append(hexify(entry))
        return out

    def thread_action(self, thread_id: int | str, action: str, exception: bool = False) -> str:
        tid = addr(thread_id)
        action = action.lower()
        if action == "continue":
            return self.send(f"continue thread=0x{tid:08x}{' EXCEPTION' if exception else ''}").text
        if action not in {"halt", "suspend", "resume"}:
            raise ValueError("action must be halt, continue, suspend or resume")
        return self.send(f"{action} thread=0x{tid:08x}").text

    def is_stopped(self, thread_id: int | str) -> dict:
        r = self.send(f"isstopped thread=0x{addr(thread_id):08x}")
        return {"stopped": True, "reason": r.text, **r.merged()}

    def context(self, thread_id: int | str, parts: list[str]) -> dict:
        valid = {"control", "int", "fp", "vr"}
        bad = set(p.lower() for p in parts) - valid
        if bad:
            raise ValueError(f"unknown context parts {sorted(bad)}; use control, int, fp, vr")
        suffix = "".join(f" {p.lower()}" for p in parts)
        return self.send(f"getcontext thread=0x{addr(thread_id):08x}{suffix}").merged()

    # ---- breakpoints ---------------------------------------------------------------------

    def breakpoint_set(self, address: int | str) -> str:
        return self.send(f"break addr=0x{addr(address):08x}").text

    def breakpoint_remove(self, address: int | str) -> str:
        return self.send(f"break addr=0x{addr(address):08x} clear").text

    def breakpoint_clear_all(self) -> str:
        return self.send("break clearall").text

    def breakpoint_check(self, address: int | str) -> dict:
        r = self.send(f"isbreak addr=0x{addr(address):08x}")
        return {**r.merged(), "text": r.text}

    def data_breakpoint(self, kind: str, address: int | str, size: int, clear: bool) -> str:
        kind = kind.lower()
        if kind not in {"read", "write", "execute"}:
            raise ValueError("kind must be read, write or execute")
        if size not in (1, 2, 4, 8):
            raise ValueError("size must be 1, 2, 4 or 8")
        return self.send(f"break {kind}=0x{addr(address):08x} size={size}{' clear' if clear else ''}").text

    # ---- memory --------------------------------------------------------------------------

    def read_memory(self, address: int | str, length: int) -> dict:
        a = addr(address)
        if not 0 < length <= MAX_MEMORY_READ:
            raise ValueError(f"length must be 1..{MAX_MEMORY_READ}")
        r = self.send(f"getmem addr=0x{a:08x} length=0x{length:08x}")
        data, unreadable = decode_getmem_lines(r.lines)
        return {"address": f"0x{a:08x}", "length": len(data), "hex": data.hex(), "unreadable_offsets": unreadable}

    def write_memory(self, address: int | str, hex_data: str) -> dict:
        a = addr(address)
        data = bytes.fromhex(hex_data.replace(" ", ""))
        if not 0 < len(data) <= MAX_MEMORY_WRITE:
            raise ValueError(f"data must be 1..{MAX_MEMORY_WRITE} bytes")
        if a + len(data) > 0x100000000:
            raise ValueError("write runs past the end of the 32-bit address space")
        written = 0
        while written < len(data):
            chunk = data[written : written + SETMEM_CHUNK]
            r = self.send(f"setmem addr=0x{a + written:08x} data={chunk.hex().upper()}")
            m = re.search(r"\d+", r.text)  # reply: "set N bytes"
            n = int(m.group()) if m else len(chunk)
            written += n
            if n < len(chunk):  # stopped at unmapped or read-only memory
                break
        return {"address": f"0x{a:08x}", "requested": len(data), "written": written}

    def memory_regions(self) -> list[dict]:
        return [hexify(r) for r in self.send("walkmem").records()]

    # ---- modules -------------------------------------------------------------------------

    def modules(self) -> list[dict]:
        return [hexify(r) for r in self.send("modules").records()]

    def module_sections(self, name: str) -> list[dict]:
        return [hexify(r) for r in self.send(f"modsections name={quote(name)}").records()]

    def xbe_info(self, name: str | None) -> dict:
        return self.send("xbeinfo running" if name is None else f"xbeinfo name={quote(name)}").merged()

    # ---- file system ---------------------------------------------------------------------

    def drives(self) -> list:
        r = self.send("drivelist")
        if r.lines:  # newer kernels: one drivename="X" line per drive
            return [d["drivename"] for d in r.records() if "drivename" in d]
        return list(r.text.strip())  # older kernels: one letter per drive in the status line

    def free_space(self, drive: str) -> dict:
        drive = drive.rstrip(":\\") + ":\\"
        d = self.send(f"drivefreespace name={quote(drive)}").merged()
        return {
            "drive": drive,
            "free_to_caller": hi_lo(d, "freetocallerhi", "freetocallerlo"),
            "total_bytes": hi_lo(d, "totalbyteshi", "totalbyteslo"),
            "total_free": hi_lo(d, "totalfreebyteshi", "totalfreebyteslo"),
            "raw": d,
        }

    @staticmethod
    def _file_entry(d: dict) -> dict:
        return {
            "name": d.get("name"),
            "size": hi_lo(d, "sizehi", "sizelo"),
            "directory": bool(d.get("directory")),
            "created": _iso(hi_lo(d, "createhi", "createlo")),
            "modified": _iso(hi_lo(d, "changehi", "changelo")),
        }

    def list_dir(self, path: str) -> list[dict]:
        return [self._file_entry(d) for d in self.send(f"dirlist name={quote(path)}").records()]

    def stat(self, path: str) -> dict:
        d = self.send(f"getfileattributes name={quote(path)}").merged()
        return {**self._file_entry({**d, "name": path}), "raw": d}

    def mkdir(self, path: str) -> str:
        return self.send(f"mkdir name={quote(path)}").text

    def rename(self, old: str, new: str) -> str:
        return self.send(f"rename name={quote(old)} newname={quote(new)}").text

    def delete(self, path: str, is_directory: bool) -> str:
        return self.send(f"delete name={quote(path)}{' dir' if is_directory else ''}").text

    # ---- network diagnostics --------------------------------------------------------------

    def nic_stats(self, device_flags: int) -> dict:
        return self.send(f"nicstats deviceflags=0x{device_flags:08x}").merged()

    def socket_info(self) -> list[dict]:
        return self.send("getsockinfo").records()

    # ---- raw ------------------------------------------------------------------------------

    def raw(self, command: str, confirm: bool) -> dict:
        command = command.strip()
        if not command or "\r" in command or "\n" in command:
            raise ValueError("send exactly one command line")
        if not is_read_only(command) and not confirm:
            raise PermissionError(
                "this command is not on the read-only list; resend with confirm=true if you intend a state change"
            )
        r = self.send(command)
        return {"status": f"0x{r.status:08X}", "text": r.text, "lines": r.lines}
