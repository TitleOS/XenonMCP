import struct

import pytest

from xenonmcp import plugin as P
from xenonmcp.gamepad import PadState

GOOD_PROLOGUE = [0x7D8802A6, 0x4BFFFC01, 0x9421FF90, 0x7C7F1B78, 0x7C9E2378, 0x7CBD2B78, 0x38600000, 0x4E800020]


class FakeConsoleMemory:
    """Console memory holding a XenonMCP module. Reading hook_status or ack_seq runs the 'plugin thread'."""

    def __init__(self, base=0x80E00000, mailbox_off=0x20030, size=0x30000, loaded=True, prologue=GOOD_PROLOGUE):
        self.base, self.mb = base, base + mailbox_off
        self.mem = bytearray(size)
        self.loaded = loaded
        mo = mailbox_off
        self.mem[mo : mo + 8] = P.MAGIC
        struct.pack_into(">II", self.mem, mo + 8, P.VERSION, 7)
        for h, (ordinal, target) in enumerate(((401, 0x816F14E8), (408, 0x816F0108))):
            struct.pack_into(">4I8I", self.mem, mo + P.OFF_HOOKS + h * P.HOOK_SIZE, ordinal, target, 0, 0, *prologue)
        self.calls = []

    def modules(self):
        mods = [{"name": "xam.xex", "base": "0x815f0000", "size": 100}]
        if self.loaded:
            mods.append({"name": "XenonMCP.xex", "base": f"0x{self.base:08x}", "size": len(self.mem)})
        return mods

    def _u32(self, off):
        return struct.unpack_from(">I", self.mem, off)[0]

    def _put(self, off, v):
        struct.pack_into(">I", self.mem, off, v)

    def read_memory(self, address, length):
        off = address - self.base
        mo = self.mb - self.base
        armed = self._u32(mo + P.OFF_ARMED) == P.ARM_KEY
        for h in range(2):  # plugin installs the hooks once armed
            st = mo + P.OFF_HOOKS + h * P.HOOK_SIZE + 8
            if armed and self._u32(st) == 0:
                self._put(st, 1)
        if off == mo + P.OFF_ACK:
            req = self._u32(mo + P.OFF_REQ)
            if req != self._u32(mo + P.OFF_ACK):
                op, user, arg, count = struct.unpack_from(">4I", self.mem, mo + P.OFF_OP)
                steps = bytes(self.mem[mo + P.OFF_STEPS : mo + P.OFF_STEPS + 12 * max(count, 1)])
                self.calls.append((op, user, arg, count, steps))
                if op == P.OP_UNHOOK:
                    self._put(mo + P.OFF_ARMED, 0)
                    for h in range(2):
                        self._put(mo + P.OFF_HOOKS + h * P.HOOK_SIZE + 8, 0)
                    result = 0
                else:
                    result = 0 if armed else 0xE0000001
                self._put(mo + P.OFF_RESULT, result)
                self._put(mo + P.OFF_ACK, req)
        return {"hex": bytes(self.mem[off : off + length]).hex()}

    def write_memory(self, address, hex_data):
        data = bytes.fromhex(hex_data)
        off = address - self.base
        self.mem[off : off + len(data)] = data
        return {"written": len(data)}


def test_find_plugin_locates_mailbox():
    fake = FakeConsoleMemory()
    assert P.find_plugin(fake)["mailbox"] == fake.mb
    assert P.find_plugin(FakeConsoleMemory(loaded=False)) is None


def test_status_reports_hooks_and_prologues():
    fake = FakeConsoleMemory()
    st = P.PluginGamepad(fake, fake.mb).status()
    assert st["heartbeat"] == 7 and not st["armed"]
    assert [h["function"] for h in st["hooks"]] == ["XamInputGetState", "XamInputGetKeystrokeEx"]
    assert st["hooks"][0]["address"] == "0x816f14e8" and st["hooks"][1]["prologue_check"] == "ok"
    assert all(h["status"] == "not installed" for h in st["hooks"])


def test_bind_arms_installs_hook_then_binds():
    fake = FakeConsoleMemory()
    g = P.PluginGamepad(fake, fake.mb)
    assert "bound" in g.bind(1)
    assert fake.calls[0][:3] == (P.OP_BIND, 1, 1)
    st = g.status()
    assert st["armed"] and all(h["status"] == "installed" for h in st["hooks"])


def test_refuses_to_arm_on_unexpected_prologue():
    fake = FakeConsoleMemory(prologue=[0x48000010] + GOOD_PROLOGUE[1:])
    with pytest.raises(P.PluginError, match="refusing to arm"):
        P.PluginGamepad(fake, fake.mb).bind(0)
    assert P.prologue_ok([0x7D8802A6, 0x41820010, 0, 0])[0] is False  # conditional branch


def test_unarmed_request_is_reported():
    fake = FakeConsoleMemory()
    with pytest.raises(P.PluginError, match="not armed"):
        P.PluginGamepad(fake, fake.mb).set_state(0, PadState(["a"]))


def test_press_writes_big_endian_pads_and_durations():
    fake = FakeConsoleMemory()
    g = P.PluginGamepad(fake, fake.mb)
    g.bind(0)
    g.press(0, ["a"], hold_ms=120, release_ms=40)
    op, user, _, count, steps = fake.calls[-1]
    assert (op, user, count) == (P.OP_QUEUE, 0, 2)
    assert steps[:12] == struct.pack(">HBBhhhh", 0x1000, 0, 0, 0, 0, 0, 0)
    mo = fake.mb - fake.base
    assert struct.unpack_from(">2I", fake.mem, mo + P.OFF_DURATIONS) == (120, 40)


def test_unhook_disarms():
    fake = FakeConsoleMemory()
    g = P.PluginGamepad(fake, fake.mb)
    g.bind(0)
    assert "removed" in g.unhook()
    st = g.status()
    assert not st["armed"] and all(h["status"] == "not installed" for h in st["hooks"])


def test_layout_matches_c_struct():
    # Mirrors the C_ASSERTs in plugin/xenonmcp_plugin.cpp.
    assert (P.OFF_ARMED, P.OFF_OP, P.OFF_REMAINING, P.OFF_KEYS, P.OFF_HOOKS, P.HOOK_SIZE) == (16, 32, 48, 80, 96, 48)
    assert P.OFF_STEPS == 192 and P.OFF_DURATIONS == 192 + 3072
