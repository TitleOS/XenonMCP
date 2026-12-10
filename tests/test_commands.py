import sys

import pytest

from xenonmcp.commands import Commands
from xenonmcp.protocol import (
    XBDM_MULTIRESPONSE,
    XBDM_NOERR,
    XBDM_CONNECTIONLOST,
    Response,
    XbdmError,
    decode_getmem_lines,
    is_read_only,
    filetime_to_unix,
    parse_kv,
    strip_status_prefix,
    unix_to_filetime,
)


class FakeConsole:
    """Records commands and replies from a script of {verb-prefix: Response}."""

    def __init__(self, script):
        self.script = script
        self.sent = []

    def __call__(self, cmd):
        self.sent.append(cmd)
        for prefix, resp in self.script.items():
            if cmd.startswith(prefix):
                return resp
        return Response(XBDM_NOERR, "OK")


def multi(*lines):
    return Response(XBDM_MULTIRESPONSE, "multiline response follows", list(lines))


def test_parse_kv_types():
    d = parse_kv('name="xboxkrnl.exe" base=0x80040000 size=0x000b4000 q=0q0000000100000002 n=12 directory')
    assert d == {"name": "xboxkrnl.exe", "base": 0x80040000, "size": 0xB4000, "q": 0x100000002, "n": 12, "directory": True}


def test_strip_status_prefix():
    assert strip_status_prefix("200- name=foo") == "name=foo"
    assert strip_status_prefix("202- multiline response follows") == "multiline response follows"
    assert strip_status_prefix("plain") == "plain"


def test_getmem_decoding_marks_unreadable():
    data, bad = decode_getmem_lines(["DEADBEEF", "??00"])
    assert data == bytes.fromhex("deadbeef0000") and bad == [4]


def test_filetime_round_trip():
    assert abs(filetime_to_unix(unix_to_filetime(1_700_000_000.5)) - 1_700_000_000.5) < 1e-6


def test_read_memory_formats_command():
    fake = FakeConsole({"getmem": multi("0102", "03")})
    out = Commands(fake).read_memory("0x82000000", 3)
    assert fake.sent == ["getmem addr=0x82000000 length=0x00000003"]
    assert out["hex"] == "010203"


def test_read_memory_rejects_bad_ranges():
    c = Commands(FakeConsole({}))
    with pytest.raises(ValueError):
        c.read_memory("0x100000000", 4)
    with pytest.raises(ValueError):
        c.read_memory(0, 0x10000)


def test_write_memory():
    fake = FakeConsole({})
    out = Commands(fake).write_memory(0x82000010, "de ad")
    assert fake.sent == ["setmem addr=0x82000010 data=DEAD"]
    assert out["written"] == 2


def test_write_memory_chunks_like_the_dll():
    fake = FakeConsole({"setmem": Response(XBDM_NOERR, "set 128 bytes")})
    Commands(fake).write_memory("0x82000000", "00" * 200)
    assert [c.split(" data=")[0] for c in fake.sent] == ["setmem addr=0x82000000", "setmem addr=0x82000080"]
    assert len(fake.sent[0].split("data=")[1]) == 256


def test_threads_with_detail():
    fake = FakeConsole({"threads": multi("4", "7"), "threadinfo": multi("suspend=0 priority=8 start=0x82001000")})
    out = Commands(fake).threads()
    assert fake.sent == ["threads", "threadinfo thread=0x00000004", "threadinfo thread=0x00000007"]
    assert out[1] == {"thread_id": "0x00000007", "suspend": 0, "priority": 8, "start": "0x82001000"}


def test_thread_ids_arrive_as_signed_decimal():
    fake = FakeConsole({"threads": multi("-83886072")})
    assert Commands(fake).threads(detail=True)[0]["thread_id"] == "0xfb000008"
    assert fake.sent[1] == "threadinfo thread=0xfb000008"


def test_context_parts_validated():
    fake = FakeConsole({"getcontext": multi("Msr=0x00009030 Iar=0x82001234")})
    out = Commands(fake).context("0x10", ["control", "int"])
    assert fake.sent == ["getcontext thread=0x00000010 control int"]
    assert out == {"msr": 0x9030, "iar": 0x82001234}
    with pytest.raises(ValueError):
        Commands(fake).context(1, ["bogus"])


def test_reboot_variants():
    fake = FakeConsole({})
    c = Commands(fake)
    c.reboot(None, None, cold=True, wait=False, stop=False)
    c.reboot(r"devkit:\game\default.xex", r"devkit:\game", cold=False, wait=True, stop=False)
    c.reboot(r"devkit:\a.xex", None, cold=False, wait=True, stop=True)
    assert fake.sent == [
        "magicboot COLD",
        'magicboot title="devkit:\\game\\default.xex" directory="devkit:\\game" WAIT',
        'magicboot title="devkit:\\a.xex" STOP',
    ]


def test_dirlist_entries():
    fake = FakeConsole({"dirlist": multi('name="default.xex" sizehi=0x0 sizelo=0x100 createhi=0x01d00000 createlo=0x0 changehi=0x0 changelo=0x0', 'name="media" sizehi=0x0 sizelo=0x0 directory')})
    out = Commands(fake).list_dir("DEVKIT:\\")
    assert fake.sent == ['dirlist name="DEVKIT:\\"']
    assert out[0]["size"] == 0x100 and out[0]["directory"] is False and out[0]["created"]
    assert out[1]["directory"] is True and out[1]["modified"] is None


def test_quote_rejects_injection():
    with pytest.raises(ValueError):
        Commands(FakeConsole({})).mkdir('a" evil=1')


def test_raw_requires_confirm_for_state_changes():
    fake = FakeConsole({})
    c = Commands(fake)
    assert c.raw("dmversion", confirm=False)["text"] == "OK"
    with pytest.raises(PermissionError):
        c.raw("magicboot cold", confirm=False)
    with pytest.raises(ValueError):
        c.raw("dbgname\r\nmagicboot", confirm=True)
    with pytest.raises(PermissionError):
        c.raw("dbgname name=renamed", confirm=False)
    assert fake.sent == ["dmversion"]


def test_read_only_classification():
    assert is_read_only("getmem addr=0x0 length=0x4")
    assert is_read_only("DBGNAME")
    assert not is_read_only("dbgname name=x")
    assert not is_read_only("setmem addr=0x0 data=00")
    assert not is_read_only("magicboot")


def test_reboot_treats_dropped_connection_as_success():
    def send(cmd):
        raise XbdmError(XBDM_CONNECTIONLOST, "lost", cmd)

    assert "rebooting" in Commands(send).reboot(None, None, cold=True, wait=False, stop=False)


def test_drivelist_both_reply_forms():
    assert Commands(FakeConsole({"drivelist": Response(XBDM_NOERR, "DEY")})).drives() == ["D", "E", "Y"]
    fake = FakeConsole({"drivelist": multi('drivename="DEVKIT"', 'drivename="HDD"')})
    assert Commands(fake).drives() == ["DEVKIT", "HDD"]


def test_free_space_multiline():
    fake = FakeConsole({"drivefreespace": multi("freetocallerhi=0x1 freetocallerlo=0x0 totalbyteshi=0x2 totalbyteslo=0x0 totalfreebyteshi=0x1 totalfreebyteslo=0x5")})
    out = Commands(fake).free_space("HDD")
    assert fake.sent == ['drivefreespace name="HDD:\\"']
    assert (out["free_to_caller"], out["total_bytes"], out["total_free"]) == (1 << 32, 2 << 32, (1 << 32) + 5)


def test_data_breakpoint():
    fake = FakeConsole({})
    Commands(fake).data_breakpoint("write", "0x82000000", 4, clear=False)
    assert fake.sent == ["break write=0x82000000 size=4"]


@pytest.mark.skipif(sys.platform != "win32", reason="needs xbdm.dll on Windows")
def test_real_dll_loads_and_translates_errors():
    from xenonmcp.xbdm import Xbdm

    x = Xbdm()
    assert "connect" in x.translate(0x82DA0100).lower()


def test_server_registers_tools():
    import asyncio

    from xenonmcp.server import mcp

    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert {"console_select", "memory_read", "fs_list", "xbdm_command", "console_reboot"} <= names


def test_dll_search_order(tmp_path, monkeypatch):
    from xenonmcp import xbdm

    monkeypatch.delenv("XENONMCP_XBDM_DLL", raising=False)
    monkeypatch.delenv("XEDK", raising=False)
    monkeypatch.setattr(xbdm, "XDK_DEFAULT", tmp_path / "nowhere")
    # A non-editable install: the package's parents hold no DLL, but the working directory (the checkout) does.
    monkeypatch.setattr(xbdm, "__file__", str(tmp_path / "site-packages" / "xenonmcp" / "xbdm.py"))
    work = tmp_path / "checkout"
    work.mkdir()
    (work / "xbdm.dll").write_bytes(b"MZ")
    monkeypatch.chdir(work)
    assert xbdm.default_dll_path() == work / "xbdm.dll"

    monkeypatch.chdir(tmp_path)  # nothing anywhere: a clear error naming every place searched
    with pytest.raises(FileNotFoundError, match="XENONMCP_XBDM_DLL"):
        xbdm.default_dll_path()

    monkeypatch.setenv("XENONMCP_XBDM_DLL", str(tmp_path / "custom.dll"))
    assert xbdm.dll_candidates() == [tmp_path / "custom.dll"]
