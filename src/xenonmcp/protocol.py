"""Parsing helpers for XBDM text-protocol replies.

XBDM replies are lines of space-separated ``key=value`` pairs and bare flags, for example
``name="xboxkrnl.exe" base=0x80040000 size=0x000b4000 check=0x00000000``. Numbers are written as
``0x`` hex (32-bit), ``0q`` hex (64-bit) or decimal; strings are double-quoted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Status codes (from the SDK's xbdm.h).
XBDM_NOERR = 0x02DA0000
XBDM_CONNECTED = 0x02DA0001
XBDM_MULTIRESPONSE = 0x02DA0002
XBDM_BINRESPONSE = 0x02DA0003
XBDM_READYFORBIN = 0x02DA0004
XBDM_DEDICATED = 0x02DA0005
XBDM_CONNECTIONLOST = 0x82DA0101

_TOKEN = re.compile(r'([A-Za-z_][\w.]*)(?:=("(?:[^"\\]|\\.)*"|\S+))?')


def parse_value(raw: str) -> int | str:
    """Convert one reply value to int where it is clearly numeric, else return the string."""
    if raw.startswith('"') and raw.endswith('"') and len(raw) >= 2:
        return raw[1:-1]
    low = raw.lower()
    try:
        if low.startswith("0q"):
            return int(low[2:], 16)
        if low.startswith("0x"):
            return int(low, 16)
        if re.fullmatch(r"-?\d+", raw):
            return int(raw)
    except ValueError:
        pass
    return raw


def parse_kv(line: str) -> dict[str, int | str | bool]:
    """Parse ``key=value`` pairs and bare flags (flags become ``True``). Keys are lower-cased."""
    out: dict[str, int | str | bool] = {}
    for m in _TOKEN.finditer(line):
        key = m.group(1).lower()
        out[key] = True if m.group(2) is None else parse_value(m.group(2))
    return out


def hi_lo(d: dict, hi: str, lo: str) -> int | None:
    """Join a ``...hi`` / ``...lo`` 32-bit pair into one 64-bit int."""
    if hi in d and lo in d and isinstance(d[hi], int) and isinstance(d[lo], int):
        return (d[hi] << 32) | d[lo]
    return None


FILETIME_UNIX_EPOCH = 116444736000000000  # 100 ns ticks between 1601-01-01 and 1970-01-01


def filetime_to_unix(ft: int) -> float:
    return (ft - FILETIME_UNIX_EPOCH) / 10_000_000


def unix_to_filetime(ts: float) -> int:
    return int(ts * 10_000_000) + FILETIME_UNIX_EPOCH


def decode_getmem_lines(lines: list[str]) -> tuple[bytes, list[int]]:
    """Decode ``getmem`` hex lines. ``??`` marks an unreadable byte; returns data plus their offsets."""
    data = bytearray()
    unreadable: list[int] = []
    for line in lines:
        s = line.strip()
        for i in range(0, len(s) - 1, 2):
            pair = s[i : i + 2]
            if pair == "??":
                unreadable.append(len(data))
                data.append(0)
            else:
                data.append(int(pair, 16))
    return bytes(data), unreadable


class XbdmError(Exception):
    def __init__(self, hr: int, message: str, command: str | None = None):
        self.hr = hr & 0xFFFFFFFF
        self.command = command
        where = f" (command: {command})" if command else ""
        super().__init__(f"0x{self.hr:08X}: {message}{where}")


# Commands that only read state. Verbs in READ_ONLY_BARE are read-only only without arguments
# (e.g. "dbgname name=x" renames the console). Used to gate the raw tool and to decide whether a
# command may be resent after a dropped connection.
READ_ONLY_BARE = {
    "altaddr", "consolefeatures", "consoletype", "dbgname", "dmversion", "drivelist", "getnetaddrs",
    "getpid", "getsockinfo", "isdebugger", "modules", "pclist", "systeminfo", "systime", "threads", "walkmem",
}
READ_ONLY_WITH_ARGS = {
    "dirlist", "drivefreespace", "getcontext", "getfileattributes", "getmem", "isbreak", "isstopped",
    "modsections", "nicstats", "threadinfo", "xbeinfo",
}


def is_read_only(command: str) -> bool:
    parts = command.strip().split()
    if not parts:
        return False
    verb = parts[0].lower()
    if verb in READ_ONLY_BARE:
        return len(parts) == 1
    return verb in READ_ONLY_WITH_ARGS


@dataclass
class Response:
    """One command's reply: the HRESULT, the status-line text, and any multiline body."""

    status: int
    text: str
    lines: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.status < 0x80000000

    def merged(self) -> dict:
        """All key=value pairs of the reply: the status text when it carries data, plus every body line."""
        d = parse_kv(self.text) if self.status != XBDM_MULTIRESPONSE and "=" in self.text else {}
        for line in self.lines:
            d.update(parse_kv(line))
        return d

    def records(self) -> list[dict]:
        return [parse_kv(l) for l in self.lines if l.strip()]


def strip_status_prefix(raw: str) -> str:
    """``DmSendCommand`` returns the full status line, e.g. ``200- name=...``; drop the code."""
    m = re.match(r"^\d{3}- ?", raw)
    return raw[m.end() :] if m else raw


def quote(s: str) -> str:
    if '"' in s or "\r" in s or "\n" in s:
        raise ValueError("XBDM string arguments cannot contain quotes or newlines")
    return f'"{s}"'
