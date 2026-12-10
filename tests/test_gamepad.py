import struct

import pytest

from xenonmcp.gamepad import Gamepad, PadState, button_mask
from xenonmcp.protocol import XBDM_NOERR, Response


class FakePad:
    def __init__(self, text="OK", binary_text="queued=2"):
        self.sent, self.binary = [], []
        self.text, self.binary_text = text, binary_text

    def send(self, cmd):
        self.sent.append(cmd)
        return Response(XBDM_NOERR, self.text)

    def send_binary(self, cmd, payloads):
        self.binary.append((cmd, payloads))
        return Response(XBDM_NOERR, self.binary_text)


def test_button_mask_matches_sdk_flags():
    assert button_mask(["a", "B", "dpad_up", "lb", "start"]) == 0x1000 | 0x2000 | 0x0001 | 0x0100 | 0x0010
    with pytest.raises(ValueError):
        button_mask(["z"])


def test_pad_state_packs_dm_xinput_gamepad():
    raw = PadState(["a"], left_trigger=1.0, left_x=-1.0, left_y=1.0).pack()
    assert len(raw) == 12
    assert struct.unpack("<HBBhhhh", raw) == (0x1000, 255, 0, -32767, 32767, 0, 0)


def test_bind_and_simple_commands():
    f = FakePad()
    g = Gamepad(f.send, f.send_binary)
    g.bind(1, 32)
    g.simple(1, "connect")
    g.simple(1, "unbind")
    assert f.sent == ["autoinput user=1 bind queuelen=32", "autoinput user=1 connect", "autoinput user=1 unbind"]
    with pytest.raises(ValueError):
        g.bind(4)


def test_set_state_sends_one_packet():
    f = FakePad()
    Gamepad(f.send, f.send_binary).set_state(0, PadState(["x"]))
    (cmd, payloads), = f.binary
    assert cmd == "autoinput user=0 setpacket" and payloads == [PadState(["x"]).pack()]


def test_press_queues_press_then_neutral_with_times():
    f = FakePad()
    out = Gamepad(f.send, f.send_binary).press(0, ["a"], hold_ms=120, release_ms=40)
    (cmd, (pads, times)), = f.binary
    assert cmd == "autoinput user=0 queuepackets count=2 timearray"
    assert pads == PadState(["a"]).pack() + PadState().pack()
    assert struct.unpack("<2I", times) == (120, 40)
    assert out["queued"] == 2


def test_query_maps_dll_key_names():
    f = FakePad(text="nQueue=64 nPacket=3 t_remain_ms=250 t_remain_count=0")
    assert Gamepad(f.send, f.send_binary).query(2) == {
        "queue_length": 64, "packets_queued": 3, "time_remaining_ms": 250, "count_remaining": 0,
    }


def test_input_owner():
    assert Gamepad(FakePad(text="system").send, None).input_process(0) == "system"
