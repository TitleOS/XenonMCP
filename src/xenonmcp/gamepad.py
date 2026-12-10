"""Virtual gamepad input through XBDM's ``autoinput`` commands.

Command shapes come from xbdm.dll's DmAutomation* implementations (docs/REVERSING.md §8):

- ``autoinput user=N bind queuelen=Q``: take over controller slot N (0-3) from physical input.
- ``autoinput user=N setpacket``: the console answers 204, then 12 bytes of DM_XINPUT_GAMEPAD follow.
- ``autoinput user=N queuepackets count=C timearray``: 204, then C*12 gamepad bytes, then C*4 bytes
  of per-packet durations in ms; the final status carries ``queued=``.
- ``queryqueue`` (nQueue, nPacket, t_remain_ms, t_remain_count), ``clearqueue``, ``unbind``,
  ``connect``, ``disconnect``, ``process`` (reply says ``system`` or ``title``).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Callable

from .protocol import Response

SendBinary = Callable[[str, list[bytes]], Response]

BUTTONS = {
    "up": 0x0001, "down": 0x0002, "left": 0x0004, "right": 0x0008,
    "start": 0x0010, "back": 0x0020, "ls": 0x0040, "rs": 0x0080,
    "lb": 0x0100, "rb": 0x0200, "guide": 0x0400, "bind": 0x0800,
    "a": 0x1000, "b": 0x2000, "x": 0x4000, "y": 0x8000,
}
ALIASES = {
    "dpad_up": "up", "dpad_down": "down", "dpad_left": "left", "dpad_right": "right",
    "left_thumb": "ls", "right_thumb": "rs", "left_shoulder": "lb", "right_shoulder": "rb",
    "xbox": "guide", "select": "back",
}
MAX_QUEUE = 256


def button_mask(names: list[str] | None) -> int:
    mask = 0
    for raw in names or []:
        name = ALIASES.get(raw.strip().lower(), raw.strip().lower())
        if name not in BUTTONS:
            raise ValueError(f"unknown button '{raw}'; use one of {sorted(BUTTONS)}")
        mask |= BUTTONS[name]
    return mask


def _stick(v: float) -> int:
    """-1.0..1.0 to the signed 16-bit range."""
    if not -1.0 <= v <= 1.0:
        raise ValueError("stick values must be between -1.0 and 1.0")
    return max(-32768, min(32767, round(v * 32767)))


def _trigger(v: float) -> int:
    if not 0.0 <= v <= 1.0:
        raise ValueError("trigger values must be between 0.0 and 1.0")
    return round(v * 255)


@dataclass
class PadState:
    buttons: list[str] | None = None
    left_trigger: float = 0.0
    right_trigger: float = 0.0
    left_x: float = 0.0
    left_y: float = 0.0
    right_x: float = 0.0
    right_y: float = 0.0

    def pack(self) -> bytes:
        """DM_XINPUT_GAMEPAD as the PC-side DLL sends it (host byte order)."""
        return struct.pack(
            "<HBBhhhh",
            button_mask(self.buttons),
            _trigger(self.left_trigger),
            _trigger(self.right_trigger),
            _stick(self.left_x),
            _stick(self.left_y),
            _stick(self.right_x),
            _stick(self.right_y),
        )


NEUTRAL = PadState()


def _user(user: int) -> int:
    if user not in (0, 1, 2, 3):
        raise ValueError("user must be 0-3")
    return user


class Gamepad:
    def __init__(self, send: Callable[[str], Response], send_binary: SendBinary):
        self.send = send
        self.send_binary = send_binary

    def bind(self, user: int, queue_length: int = 64) -> str:
        if not 1 <= queue_length <= MAX_QUEUE:
            raise ValueError(f"queue_length must be 1..{MAX_QUEUE}")
        return self.send(f"autoinput user={_user(user)} bind queuelen={queue_length}").text

    def simple(self, user: int, verb: str) -> str:
        assert verb in {"unbind", "connect", "disconnect", "clearqueue"}
        return self.send(f"autoinput user={_user(user)} {verb}").text

    def input_process(self, user: int) -> str:
        text = self.send(f"autoinput user={_user(user)} process").text.lower()
        return "system" if "system" in text else ("title" if "title" in text else text)

    def set_state(self, user: int, state: PadState) -> str:
        return self.send_binary(f"autoinput user={_user(user)} setpacket", [state.pack()]).text

    def queue(self, user: int, steps: list[tuple[PadState, int]]) -> dict:
        """Queue (state, duration_ms) steps; the console plays them back in order."""
        if not 1 <= len(steps) <= MAX_QUEUE:
            raise ValueError(f"between 1 and {MAX_QUEUE} steps")
        for _, ms in steps:
            if not 0 < ms <= 60_000:
                raise ValueError("each duration must be 1..60000 ms")
        pads = b"".join(s.pack() for s, _ in steps)
        times = struct.pack(f"<{len(steps)}I", *(ms for _, ms in steps))
        r = self.send_binary(f"autoinput user={_user(user)} queuepackets count={len(steps)} timearray", [pads, times])
        return {"queued": r.merged().get("queued"), "text": r.text}

    def press(self, user: int, buttons: list[str], hold_ms: int = 100, release_ms: int = 50) -> dict:
        """Press buttons for hold_ms, then return to neutral for release_ms."""
        return self.queue(user, [(PadState(buttons=buttons), hold_ms), (NEUTRAL, release_ms)])

    def query(self, user: int) -> dict:
        d = self.send(f"autoinput user={_user(user)} queryqueue").merged()
        return {
            "queue_length": d.get("nqueue"),
            "packets_queued": d.get("npacket"),
            "time_remaining_ms": d.get("t_remain_ms"),
            "count_remaining": d.get("t_remain_count"),
        }
