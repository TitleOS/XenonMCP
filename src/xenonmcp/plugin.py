"""PC side of the XenonMCP console plugin (plugin/xenonmcp_plugin.cpp).

The plugin exposes a mailbox in its own data section. We find the module with XBDM's ``modules``
command, scan it for the mailbox magic, and drive it with ``getmem`` / ``setmem``. This works with
any XBDM build that has those two commands, including the community one on RGH / Bad Update consoles.
"""

from __future__ import annotations

import struct
import time

from .commands import Commands
from .gamepad import MAX_QUEUE, NEUTRAL, PadState, _user

MODULE_NAME = "xenonmcp.xex"
MAGIC = b"XMCPMBX1"
VERSION = 3
ARM_KEY = 0x41524D31

# Field offsets in `struct Mailbox` (big-endian, see the C source).
OFF_VERSION, OFF_HEARTBEAT, OFF_ARMED = 8, 12, 16
OFF_REQ, OFF_ACK, OFF_RESULT = 20, 24, 28
OFF_OP = 32  # op, user, arg, count
OFF_REMAINING, OFF_BOUND = 48, 64
OFF_KEYS = 80  # keys_injected, keys_dropped
OFF_HOOKS, HOOK_SIZE = 96, 48  # per hook: ordinal, target, status, calls, code[8]
OFF_STEPS = 192
OFF_DURATIONS = OFF_STEPS + 12 * MAX_QUEUE
MAILBOX_SIZE = OFF_DURATIONS + 4 * MAX_QUEUE

OP_BIND, OP_UNBIND, OP_SET_STATE, OP_QUEUE, OP_CLEAR, OP_UNHOOK = 1, 2, 3, 4, 5, 6
ERRORS = {0xE0000001: "plugin is not armed", 0xE0000002: "plugin rejected the arguments",
          0xE0000003: "input hooks are not installed"}
HOOK_NAMES = {401: "XamInputGetState", 408: "XamInputGetKeystrokeEx"}
HOOK_STATES = {0: "not installed", 1: "installed", 2: "refused (unexpected prologue)", 3: "function not found"}
MFLR_R12 = 0x7D8802A6


def prologue_ok(code: list[int]) -> tuple[bool, str]:
    """The plugin may only patch a function whose first 4 instructions are what we expect: a normal
    prologue starting with mflr r12, with no conditional branch, blr or bctr among them."""
    if not code or code[0] != MFLR_R12:
        return False, f"first instruction is 0x{code[0] if code else 0:08x}, expected mflr r12"
    for ins in code[:4]:
        op, xo = ins >> 26, (ins >> 1) & 0x3FF
        if op == 16 or (op == 19 and xo in (16, 528)) or (op == 18 and ins & 3 != 1):
            return False, f"branch 0x{ins:08x} inside the bytes to patch"
    return True, "ok"


class PluginError(Exception):
    pass


def find_plugin(cmds: Commands) -> dict | None:
    """Return {'base', 'size', 'mailbox'} for a loaded XenonMCP plugin, or None."""
    mod = next((m for m in cmds.modules() if str(m.get("name", "")).lower() == MODULE_NAME), None)
    if mod is None:
        return None
    base = int(mod["base"], 16) if isinstance(mod["base"], str) else mod["base"]
    size = mod["size"]
    step = 0x4000 - len(MAGIC)  # overlap reads so the magic cannot straddle two of them
    for off in range(0, size, step):
        chunk = bytes.fromhex(cmds.read_memory(base + off, min(0x4000, size - off))["hex"])
        i = chunk.find(MAGIC)
        if i >= 0:
            return {"base": base, "size": size, "mailbox": base + off + i}
    raise PluginError("XenonMCP.xex is loaded but its mailbox was not found (version mismatch?)")


def pack_pad(state: PadState) -> bytes:
    """XINPUT_GAMEPAD in the console's byte order (big-endian)."""
    return struct.pack(">HBBhhhh", *struct.unpack("<HBBhhhh", state.pack()))


class PluginGamepad:
    """Same interface as gamepad.Gamepad, backed by the console plugin's mailbox."""

    def __init__(self, cmds: Commands, mailbox: int, timeout_s: float = 2.0):
        self.c = cmds
        self.mb = mailbox
        self.timeout_s = timeout_s

    # -- raw access --
    def _read(self, off: int, n: int) -> bytes:
        return bytes.fromhex(self.c.read_memory(self.mb + off, n)["hex"])

    def _u32(self, off: int) -> int:
        return struct.unpack(">I", self._read(off, 4))[0]

    def _write(self, off: int, data: bytes) -> None:
        self.c.write_memory(self.mb + off, data.hex())

    def status(self) -> dict:
        head = self._read(0, OFF_STEPS)
        if head[:8] != MAGIC:
            raise PluginError("mailbox magic missing; was the plugin unloaded? run console_rescan")
        version, heartbeat = struct.unpack_from(">II", head, OFF_VERSION)
        if version != VERSION:
            raise PluginError(f"plugin mailbox version {version}, server expects {VERSION}; rebuild/reload the plugin")
        armed = struct.unpack_from(">I", head, OFF_ARMED)[0] == ARM_KEY
        remaining = struct.unpack_from(">4I", head, OFF_REMAINING)
        bound = struct.unpack_from(">4I", head, OFF_BOUND)
        injected, dropped = struct.unpack_from(">II", head, OFF_KEYS)
        hooks = []
        for h in range(2):
            ordinal, target, status, calls, *code = struct.unpack_from(">12I", head, OFF_HOOKS + h * HOOK_SIZE)
            ok, why = prologue_ok(code)
            hooks.append({"function": HOOK_NAMES.get(ordinal, f"xam #{ordinal}"), "address": f"0x{target:08x}",
                          "status": HOOK_STATES.get(status, f"unknown ({status})"), "calls": calls,
                          "prologue": [f"0x{i:08x}" for i in code[:4]], "prologue_check": why})
        return {"version": version, "heartbeat": heartbeat, "armed": armed, "hooks": hooks,
                "keys_injected": injected, "physical_keys_dropped": dropped,
                "queue_remaining": list(remaining), "bound": [bool(b) for b in bound]}

    def arm(self) -> None:
        """Let the plugin install its input hooks, after checking each target's prologue."""
        st = self.status()
        if all(h["status"] == "installed" for h in st["hooks"]):
            return
        bad = [f"{h['function']}: {h['prologue_check']}" for h in st["hooks"] if h["prologue_check"] != "ok"]
        if bad:
            raise PluginError("refusing to arm the input hooks: " + "; ".join(bad))
        self._write(OFF_ARMED, struct.pack(">I", ARM_KEY))
        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            states = [self._u32(OFF_HOOKS + h * HOOK_SIZE + 8) for h in range(2)]
            if all(s == 1 for s in states):
                return
            if any(s in (2, 3) for s in states):
                raise PluginError("input hooks: " + ", ".join(HOOK_STATES[s] for s in states))
            time.sleep(0.01)
        raise PluginError("plugin did not install the input hooks in time")

    def unhook(self) -> str:
        """Remove the input hooks entirely (xam restored, no per-read overhead)."""
        self._request(OP_UNHOOK, 0)
        return "input hooks removed; XamInputGetState and XamInputGetKeystrokeEx restored"

    def _request(self, op: int, user: int, arg: int = 0, count: int = 0) -> int:
        seq = (self._u32(OFF_REQ) + 1) & 0xFFFFFFFF
        self._write(OFF_OP, struct.pack(">4I", op, _user(user), arg, count))
        self._write(OFF_REQ, struct.pack(">I", seq))  # written last: the plugin acts on this
        deadline = time.monotonic() + self.timeout_s
        while time.monotonic() < deadline:
            if self._u32(OFF_ACK) == seq:
                result = self._u32(OFF_RESULT)
                if result in ERRORS:
                    raise PluginError(ERRORS[result])
                return result
            time.sleep(0.01)
        raise PluginError("plugin did not answer (its thread may have stopped); run console_rescan")

    # -- Gamepad interface --
    def bind(self, user: int, queue_length: int = 64, report_connected: bool = True) -> str:
        self.arm()
        self._request(OP_BIND, user, 1 if report_connected else 0)
        return "bound (virtual pad overrides this slot)"

    def simple(self, user: int, verb: str) -> str:
        if verb == "unbind":
            self._request(OP_UNBIND, user)
            return "unbound (physical controller restored)"
        if verb == "clearqueue":
            self._request(OP_CLEAR, user)
            return "cleared"
        if verb in ("connect", "disconnect"):
            return "not needed with the XenonMCP plugin (binding creates the virtual controller)"
        raise ValueError(verb)

    def input_process(self, user: int) -> str:
        raise PluginError("input owner is not available through the XenonMCP plugin")

    def set_state(self, user: int, state: PadState) -> str:
        self._write(OFF_STEPS, pack_pad(state))
        self._request(OP_SET_STATE, user)
        return "set"

    def queue(self, user: int, steps: list[tuple[PadState, int]]) -> dict:
        if not 1 <= len(steps) <= MAX_QUEUE:
            raise ValueError(f"between 1 and {MAX_QUEUE} steps")
        for _, ms in steps:
            if not 0 < ms <= 60_000:
                raise ValueError("each duration must be 1..60000 ms")
        self._write(OFF_STEPS, b"".join(pack_pad(s) for s, _ in steps))
        self._write(OFF_DURATIONS, struct.pack(f">{len(steps)}I", *(ms for _, ms in steps)))
        self._request(OP_QUEUE, user, count=len(steps))
        return {"queued": len(steps)}

    def press(self, user: int, buttons: list[str], hold_ms: int = 100, release_ms: int = 50) -> dict:
        return self.queue(user, [(PadState(buttons=buttons), hold_ms), (NEUTRAL, release_ms)])

    def query(self, user: int) -> dict:
        st = self.status()
        return {"queue_remaining": st["queue_remaining"][_user(user)], "bound": st["bound"][user]}

