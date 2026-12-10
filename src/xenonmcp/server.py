"""XenonMCP server: XBDM text commands exposed as MCP tools.

Tools that change console state take ``confirm``; they refuse to run unless it is true.
"""

from __future__ import annotations

import functools
import os
import tempfile
import threading
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from pydantic import BaseModel, Field
from mcp.server.mcpserver.exceptions import ToolError

from .commands import Commands
from .gamepad import Gamepad, PadState
from .imaging import dds_to_png
from .xbdm import Connection, Xbdm, XbdmError

mcp = MCPServer(
    "xenonmcp",
    instructions=(
        "Controls an Xbox 360 development kit through the Xbox Debug Monitor (XBDM). Call console_select "
        "first unless XENONMCP_CONSOLE is set. Addresses are 32-bit and may be given as 0x-prefixed hex. "
        "Tools that change console state require confirm=true; ask the user before setting it."
    ),
)

_state_lock = threading.Lock()
_xbdm: Xbdm | None = None
_conn: Connection | None = None


def _session() -> tuple[Xbdm, Commands]:
    global _xbdm, _conn
    with _state_lock:
        if _xbdm is None:
            _xbdm = Xbdm()
            if os.environ.get("XENONMCP_CONSOLE"):
                _xbdm.set_target(os.environ["XENONMCP_CONSOLE"])
            _conn = Connection(_xbdm)
        assert _conn is not None
        return _xbdm, Commands(_conn.send)


def _cmds() -> Commands:
    return _session()[1]


def _pad() -> Gamepad:
    _session()
    assert _conn is not None
    return Gamepad(_conn.send, _conn.send_binary)


def tool(fn):
    """Register fn as a tool, reporting expected failures to the model as plain tool errors."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (XbdmError, PermissionError, ValueError, OSError) as e:
            raise ToolError(str(e)) from e

    return mcp.tool()(wrapper)


def _require(confirm: bool, what: str) -> None:
    if not confirm:
        raise PermissionError(f"{what} changes console state; call again with confirm=true once the user agrees")


# ---- console ------------------------------------------------------------------------------


@tool
def console_select(name_or_ip: str) -> dict:
    """Choose which devkit to talk to (Neighborhood name or IP address) and check that it answers."""
    x, c = _session()
    assert _conn is not None
    _conn.close()
    x.set_target(name_or_ip)
    return {"target": x.get_target(), "debug_name": c.send("dbgname").text}


@tool
def console_info() -> dict:
    """Name, console type, features, system info, XBDM version, running title, PID and clock."""
    return _cmds().info()


@tool
def console_sync_time(confirm: bool = False) -> dict:
    """Set the console clock to this PC's current UTC time (setsystime)."""
    _require(confirm, "Setting the clock")
    return {"system_time_utc": _cmds().sync_time_from_host()}


@tool
def console_reboot(
    title: str | None = None,
    directory: str | None = None,
    cold: bool = False,
    wait_for_debugger: bool = False,
    stop_at_entry: bool = False,
    confirm: bool = False,
) -> dict:
    """Reboot the console (magicboot), optionally launching a title such as 'devkit:\\game\\default.xex'.

    cold = full power-cycle style reboot; wait_for_debugger = hold the title until a debugger attaches;
    stop_at_entry = break at the title's entry point.
    """
    _require(confirm, "Rebooting")
    text = _cmds().reboot(title, directory, cold, wait_for_debugger, stop_at_entry)
    if _conn is not None:
        _conn.close()
    return {"result": text}


@tool
def console_net_addresses() -> dict:
    """Debug and title IP addresses of the console (getnetaddrs, altaddr)."""
    return _cmds().net_addresses()


@tool
def screenshot(max_width: int = 1280, save_path: str | None = None) -> list:
    """Capture what the console is displaying and return it as a PNG image.

    max_width shrinks large frames (0 keeps full size). save_path also writes the PNG to this PC.
    """
    x, _ = _session()
    with tempfile.TemporaryDirectory(prefix="xenonmcp-") as tmp:
        dds = Path(tmp) / "frame.dds"
        x.screenshot(str(dds))
        width, height, png = dds_to_png(dds.read_bytes(), max_width)
    info = {"width": width, "height": height}
    if save_path:
        out = Path(save_path).resolve()
        out.write_bytes(png)
        info["saved_to"] = str(out)
    return [Image(data=png, format="png"), info]


# ---- execution ----------------------------------------------------------------------------


@tool
def debug_stop(confirm: bool = False) -> dict:
    """Freeze execution of the running title (all threads)."""
    _require(confirm, "Stopping execution")
    return {"result": _cmds().stop()}


@tool
def debug_go(confirm: bool = False) -> dict:
    """Resume execution after a stop or breakpoint."""
    _require(confirm, "Resuming execution")
    return {"result": _cmds().go()}


@tool
def threads_list(detail: bool = True) -> list[dict]:
    """List thread IDs, with per-thread info (priority, TLS, start address, suspend count) when detail is true."""
    return _cmds().threads(detail)


@tool
def thread_control(thread_id: str, action: str, pass_exception: bool = False, confirm: bool = False) -> dict:
    """Halt, continue, suspend or resume one thread. pass_exception only applies to continue."""
    _require(confirm, f"Thread {action}")
    return {"result": _cmds().thread_action(thread_id, action, pass_exception)}


@tool
def thread_is_stopped(thread_id: str) -> dict:
    """Whether a thread is stopped, and why (breakpoint, exception, ...). Errors if it is running."""
    return _cmds().is_stopped(thread_id)


@tool
def thread_context(thread_id: str, parts: list[str] | None = None) -> dict:
    """Registers of a stopped thread. parts: any of control, int, fp, vr (default control+int)."""
    return _cmds().context(thread_id, parts or ["control", "int"])


# ---- breakpoints --------------------------------------------------------------------------


@tool
def breakpoint_set(address: str, confirm: bool = False) -> dict:
    """Set an execution breakpoint."""
    _require(confirm, "Setting a breakpoint")
    return {"result": _cmds().breakpoint_set(address)}


@tool
def breakpoint_remove(address: str = "", all: bool = False, confirm: bool = False) -> dict:
    """Remove the breakpoint at address, or every breakpoint when all is true."""
    _require(confirm, "Removing breakpoints")
    c = _cmds()
    return {"result": c.breakpoint_clear_all() if all else c.breakpoint_remove(address)}


@tool
def breakpoint_check(address: str) -> dict:
    """Whether a breakpoint exists at address and its type."""
    return _cmds().breakpoint_check(address)


@tool
def breakpoint_data(kind: str, address: str, size: int = 4, clear: bool = False, confirm: bool = False) -> dict:
    """Set or clear a hardware data breakpoint. kind: read, write or execute; size: 1, 2, 4 or 8."""
    _require(confirm, "Changing a data breakpoint")
    return {"result": _cmds().data_breakpoint(kind, address, size, clear)}


# ---- memory -------------------------------------------------------------------------------


@tool
def memory_read(address: str, length: int = 256) -> dict:
    """Read up to 16 KB of console memory as hex. Unreadable bytes read as 00 and are listed by offset."""
    return _cmds().read_memory(address, length)


@tool
def memory_write(address: str, hex_data: str, confirm: bool = False) -> dict:
    """Write up to 4 KB (given as hex) to console memory."""
    _require(confirm, "Writing memory")
    return _cmds().write_memory(address, hex_data)


@tool
def memory_regions() -> list[dict]:
    """Committed virtual memory regions (base, size, protection)."""
    return _cmds().memory_regions()


# ---- modules ------------------------------------------------------------------------------


@tool
def modules_list() -> list[dict]:
    """Loaded modules with base address, size, timestamp and checksum."""
    return _cmds().modules()


@tool
def module_sections(module_name: str) -> list[dict]:
    """Sections of one loaded module (name, base, size, index, flags)."""
    return _cmds().module_sections(module_name)


@tool
def xex_info(path: str | None = None) -> dict:
    """Executable info for a XEX on the console, or for the running title when path is omitted."""
    return _cmds().xbe_info(path)


# ---- file system --------------------------------------------------------------------------


@tool
def fs_drives() -> list:
    """Drive letters the console exposes (e.g. DEVKIT, HDD, GAME)."""
    return _cmds().drives()


@tool
def fs_free_space(drive: str) -> dict:
    """Free and total bytes on one drive."""
    return _cmds().free_space(drive)


@tool
def fs_list(path: str) -> list[dict]:
    """List a console directory, e.g. 'DEVKIT:\\'."""
    return _cmds().list_dir(path)


@tool
def fs_stat(path: str) -> dict:
    """Size, timestamps and directory flag of one console file."""
    return _cmds().stat(path)


@tool
def fs_mkdir(path: str, confirm: bool = False) -> dict:
    """Create a directory on the console."""
    _require(confirm, "Creating a directory")
    return {"result": _cmds().mkdir(path)}


@tool
def fs_rename(old_path: str, new_path: str, confirm: bool = False) -> dict:
    """Rename or move a console file or directory."""
    _require(confirm, "Renaming")
    return {"result": _cmds().rename(old_path, new_path)}


@tool
def fs_delete(path: str, is_directory: bool = False, confirm: bool = False) -> dict:
    """Delete a console file, or an empty directory when is_directory is true."""
    _require(confirm, "Deleting")
    return {"result": _cmds().delete(path, is_directory)}


@tool
def fs_download(remote_path: str, local_path: str) -> dict:
    """Copy a console file to this PC."""
    x, _ = _session()
    x.receive_file(str(Path(local_path).resolve()), remote_path)
    return {"local_path": str(Path(local_path).resolve()), "bytes": Path(local_path).stat().st_size}


@tool
def fs_upload(local_path: str, remote_path: str, confirm: bool = False) -> dict:
    """Copy a file from this PC to the console, overwriting any existing file."""
    _require(confirm, "Uploading")
    x, _ = _session()
    p = Path(local_path).resolve()
    x.send_file(str(p), remote_path)
    return {"remote_path": remote_path, "bytes": p.stat().st_size}


# ---- network ------------------------------------------------------------------------------


@tool
def net_nic_stats(device_flags: int = 0) -> dict:
    """Network interface counters (nicstats)."""
    return _cmds().nic_stats(device_flags)


@tool
def net_sockets() -> list[dict]:
    """Open sockets on the console (getsockinfo)."""
    return _cmds().socket_info()


# ---- gamepad input ------------------------------------------------------------------------

BUTTON_HELP = "Buttons: a b x y lb rb ls rs start back guide up down left right."


class PadStep(BaseModel):
    buttons: list[str] = Field(default_factory=list, description=BUTTON_HELP)
    left_trigger: float = Field(0.0, ge=0.0, le=1.0)
    right_trigger: float = Field(0.0, ge=0.0, le=1.0)
    left_x: float = Field(0.0, ge=-1.0, le=1.0)
    left_y: float = Field(0.0, ge=-1.0, le=1.0, description="+1 is up")
    right_x: float = Field(0.0, ge=-1.0, le=1.0)
    right_y: float = Field(0.0, ge=-1.0, le=1.0)
    duration_ms: int = Field(100, ge=1, le=60000)

    def state(self) -> PadState:
        return PadState(self.buttons, self.left_trigger, self.right_trigger, self.left_x, self.left_y,
                        self.right_x, self.right_y)


@tool
def pad_bind(user: int = 0, queue_length: int = 64, connect_virtual: bool = True, confirm: bool = False) -> dict:
    """Take over controller slot `user` (0-3) so the other pad_* tools drive it.

    Physical input on that slot is ignored until pad_release. connect_virtual also plugs in a
    virtual controller, which is needed when no real one is connected to that slot.
    """
    _require(confirm, "Taking over a controller")
    p = _pad()
    out = {"bind": p.bind(user, queue_length)}
    if connect_virtual:
        out["connect"] = p.simple(user, "connect")
    return out


@tool
def pad_release(user: int = 0, disconnect_virtual: bool = True) -> dict:
    """Give controller slot `user` back to physical input (and unplug the virtual controller)."""
    p = _pad()
    out = {}
    if disconnect_virtual:
        out["disconnect"] = p.simple(user, "disconnect")
    out["unbind"] = p.simple(user, "unbind")
    return out


@tool
def pad_press(buttons: list[str], user: int = 0, hold_ms: int = 100, release_ms: int = 50) -> dict:
    """Press and release buttons on a bound controller.
    Buttons: a b x y lb rb ls rs start back guide up down left right."""
    return _pad().press(user, buttons, hold_ms, release_ms)


@tool
def pad_sequence(steps: list[PadStep], user: int = 0) -> dict:
    """Play a timed sequence of controller states (buttons, triggers 0..1, sticks -1..1), up to 256 steps.
    End with an empty step if the pad should return to neutral."""
    return _pad().queue(user, [(s.state(), s.duration_ms) for s in steps])


@tool
def pad_set_state(state: PadStep, user: int = 0) -> dict:
    """Hold a controller state until changed (duration_ms is ignored). Send an empty state to let go."""
    return {"result": _pad().set_state(user, state.state())}


@tool
def pad_queue_status(user: int = 0) -> dict:
    """How many queued input steps remain and how long they will take."""
    return _pad().query(user)


@tool
def pad_queue_clear(user: int = 0) -> dict:
    """Drop all queued input steps."""
    return {"result": _pad().simple(user, "clearqueue")}


@tool
def pad_input_owner(user: int = 0) -> dict:
    """Whether controller input currently goes to the system UI (guide, dashboard) or the title."""
    return {"owner": _pad().input_process(user)}


# ---- raw ----------------------------------------------------------------------------------


@tool
def xbdm_command(command: str, confirm: bool = False) -> dict:
    """Send one raw XBDM text command and return the reply. Read-only verbs run directly; anything
    else needs confirm=true. Commands that transfer binary data are refused."""
    return _cmds().raw(command, confirm)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
