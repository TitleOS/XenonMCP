"""XenonMCP server: Xbox 360 control over XBDM (devkits) and Aurora (RGH / Bad Update consoles).

Tools that change console state take ``confirm``; they refuse to run unless it is true.
"""

from __future__ import annotations

import functools
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from pydantic import BaseModel, Field
from mcp.server.mcpserver.exceptions import ToolError

from .aurora import Aurora, AuroraConfig, AuroraError, AuroraUnavailable, bmp_to_rgb
from .commands import Commands
from .gamepad import Gamepad, PadState
from .plugin import PluginError, PluginGamepad, find_plugin
from .imaging import dds_to_png, downscale, png_encode
from .install import CopyJob, plan_copy
from .xbdm import Connection, Xbdm, XbdmError

mcp = MCPServer(
    "xenonmcp",
    instructions=(
        "Controls an Xbox 360. Two kinds of console are supported. An 'xdk' devkit is driven through the "
        "Xbox Debug Monitor (XBDM): memory, threads, breakpoints, files, screenshots, gamepad input. A "
        "'jailbroken' retail console (RGH/JTAG or Bad Update) running Aurora is driven through Aurora's "
        "NOVA web API and FTP server (aurora_* tools); XBDM tools also work on it only when the XBDM "
        "plugin is loaded (xbdm_plugin=true). Call console_select first unless XENONMCP_CONSOLE is set. "
        "Tools that change console state require confirm=true; ask the user before setting it."
    ),
)

KINDS = ("xdk", "jailbroken")
VARIANTS = (None, "rgh", "jtag", "bad_update")


@dataclass
class Target:
    host: str
    kind: str = "xdk"
    variant: str | None = None
    xbdm_plugin: bool = False
    input_backend: str | None = None  # "autoinput" (devkit XBDM), "plugin" (XenonMCP.xex) or None
    plugin: dict | None = None
    scanned: bool = False

    @property
    def has_xbdm(self) -> bool:
        return self.kind == "xdk" or self.xbdm_plugin

    @property
    def has_aurora(self) -> bool:
        return self.kind == "jailbroken"


_state_lock = threading.Lock()
_xbdm: Xbdm | None = None
_conn: Connection | None = None
_target: Target | None = None
_aurora: Aurora | None = None


def _env_target() -> Target | None:
    host = os.environ.get("XENONMCP_CONSOLE")
    if not host:
        return None
    return Target(host, os.environ.get("XENONMCP_CONSOLE_KIND", "xdk"), os.environ.get("XENONMCP_VARIANT") or None,
                  os.environ.get("XENONMCP_XBDM_PLUGIN", "").lower() in ("1", "true", "yes"))


def _current_target() -> Target:
    global _target
    if _target is None:
        _target = _env_target()
    if _target is None:
        raise PermissionError("no console selected; call console_select first")
    return _target


def _session() -> tuple[Xbdm, Commands]:
    """XBDM session for the selected console; refuses consoles without XBDM."""
    global _xbdm, _conn
    t = _current_target()
    if not t.has_xbdm:
        raise PermissionError(
            f"{t.host} is a {t.variant or 'jailbroken'} console without the XBDM plugin, so XBDM tools are "
            "unavailable; use the aurora_* tools, or reselect it with xbdm_plugin=true if the plugin is loaded"
        )
    with _state_lock:
        if _xbdm is None:
            _xbdm = Xbdm()
            _xbdm.set_target(t.host)
            _conn = Connection(_xbdm)
        assert _conn is not None
        return _xbdm, Commands(_conn.send)


def _aurora_client() -> Aurora:
    global _aurora
    t = _current_target()
    if not t.has_aurora:
        raise PermissionError(f"{t.host} is an XDK devkit; Aurora tools are for RGH/Bad Update consoles")
    with _state_lock:
        if _aurora is None or _aurora.cfg.host != t.host:
            e = os.environ
            _aurora = Aurora(AuroraConfig(
                host=t.host,
                nova_port=int(e.get("XENONMCP_NOVA_PORT", 9999)),
                nova_user=e.get("XENONMCP_NOVA_USER", "xboxhttp"),
                nova_password=e.get("XENONMCP_NOVA_PASSWORD", "xboxhttp"),
                ftp_port=int(e.get("XENONMCP_FTP_PORT", 21)),
                ftp_user=e.get("XENONMCP_FTP_USER", "xboxftp"),
                ftp_password=e.get("XENONMCP_FTP_PASSWORD", "xboxftp"),
            ))
        return _aurora


def _cmds() -> Commands:
    return _session()[1]


PLUGIN_HINT = (
    "Gamepad input needs the XenonMCP console plugin (plugin/build/XenonMCP.xex) on jailbroken consoles. "
    "Load it (DashLaunch plugin slot), then run console_rescan."
)


def _detect_input(t: Target) -> dict:
    """Work out how gamepad input can reach this console and remember it on the target."""
    t.input_backend, t.plugin, t.scanned = None, None, True
    if t.kind == "xdk":
        t.input_backend = "autoinput"
        return {"gamepad": "devkit XBDM autoinput"}
    if not t.has_xbdm:
        return {"gamepad": "unavailable: needs the XBDM plugin plus the XenonMCP plugin. " + PLUGIN_HINT}
    try:
        found = find_plugin(_cmds())
    except (XbdmError, PluginError) as e:
        return {"gamepad": f"unavailable: plugin scan failed ({e}). " + PLUGIN_HINT}
    if not found:
        return {"gamepad": "unavailable: XenonMCP plugin not loaded. " + PLUGIN_HINT}
    t.input_backend, t.plugin = "plugin", found
    info = {"gamepad": "XenonMCP plugin", "plugin_mailbox": f"0x{found['mailbox']:08x}"}
    try:
        info["plugin_status"] = PluginGamepad(_cmds(), found["mailbox"]).status()
    except (XbdmError, PluginError) as e:
        info["plugin_status"] = {"error": str(e)}
    return info


def _pad():
    t = _current_target()
    if not t.scanned:
        _detect_input(t)
    if t.input_backend == "autoinput":
        _session()
        assert _conn is not None
        return Gamepad(_conn.send, _conn.send_binary)
    if t.input_backend == "plugin" and t.plugin:
        return PluginGamepad(_cmds(), t.plugin["mailbox"])
    raise PermissionError(f"gamepad input is not available on {t.host}. {PLUGIN_HINT}")


def tool(fn):
    """Register fn as a tool, reporting expected failures to the model as plain tool errors."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (XbdmError, AuroraError, PluginError, PermissionError, ValueError, OSError) as e:
            raise ToolError(str(e)) from e

    return mcp.tool()(wrapper)


def _require(confirm: bool, what: str) -> None:
    if not confirm:
        raise PermissionError(f"{what} changes console state; call again with confirm=true once the user agrees")


def _png_result(width: int, height: int, png: bytes, save_path: str | None, extra: dict | None = None) -> list:
    info = {"width": width, "height": height, **(extra or {})}
    if save_path:
        out = Path(save_path).resolve()
        out.write_bytes(png)
        info["saved_to"] = str(out)
    return [Image(data=png, format="png"), info]


# ---- console ------------------------------------------------------------------------------


@tool
def console_select(
    name_or_ip: str,
    kind: str = "xdk",
    variant: str | None = None,
    xbdm_plugin: bool = False,
) -> dict:
    """Choose the console to control and check that it answers.

    kind: 'xdk' for a development kit, or 'jailbroken' for a retail console running Aurora.
    variant (jailbroken only): 'rgh', 'jtag' or 'bad_update'. Bad Update does not survive a power
    cycle, so a reboot or shutdown drops the exploit until it is run again.
    xbdm_plugin: the jailbroken console also runs the XBDM plugin, so XBDM tools work on it too.
    """
    global _target, _xbdm, _conn, _aurora
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if variant not in VARIANTS:
        raise ValueError("variant must be rgh, jtag, bad_update or omitted")
    if kind == "xdk" and (variant or xbdm_plugin):
        raise ValueError("variant and xbdm_plugin only apply to jailbroken consoles")
    with _state_lock:
        if _conn is not None:
            _conn.close()
        _target = Target(name_or_ip, kind, variant, xbdm_plugin)
        _aurora = None
        if _xbdm is not None:
            _xbdm.set_target(name_or_ip)
    t = _target
    out: dict = {"target": t.host, "kind": t.kind, "variant": t.variant,
                 "backends": [b for b, ok in (("xbdm", t.has_xbdm), ("aurora", t.has_aurora)) if ok]}
    if t.has_xbdm:
        try:
            out["xbdm_debug_name"] = _cmds().send("dbgname").text
        except XbdmError as e:
            out["xbdm_error"] = str(e)
    if t.has_aurora:
        try:
            out["aurora_plugin"] = _aurora_client().nova.get("/plugin")
        except AuroraError as e:
            out["aurora_error"] = str(e)
    out.update(_detect_input(t))
    return out


@tool
def console_rescan() -> dict:
    """Re-check the selected console's capabilities, for example after loading the XenonMCP plugin."""
    t = _current_target()
    return {"target": t.host, "kind": t.kind, **_detect_input(t)}


@tool
def console_info() -> dict:
    """Identity and state of the selected console from every available backend.

    XDK/XBDM: name, type, features, system info, XBDM version, running title, PID, clock.
    Aurora: running title, system, temperatures, memory, SMC, profiles, DashLaunch, NOVA plugin.
    """
    t = _current_target()
    out: dict = {"target": t.host, "kind": t.kind, "variant": t.variant}
    if t.has_xbdm:
        out["xbdm"] = _cmds().info()
    if t.has_aurora:
        out["aurora"] = _aurora_client().status()
    return out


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

    Uses XBDM when available (exact frame buffer), otherwise Aurora's screen capture.
    max_width shrinks large frames (0 keeps full size). save_path also writes the PNG to this PC.
    """
    t = _current_target()
    if t.has_xbdm:
        x, _ = _session()
        with tempfile.TemporaryDirectory(prefix="xenonmcp-") as tmp:
            dds = Path(tmp) / "frame.dds"
            x.screenshot(str(dds))
            width, height, png = dds_to_png(dds.read_bytes(), max_width)
        return _png_result(width, height, png, save_path, {"source": "xbdm"})
    meta, bmp = _aurora_client().screenshot_bmp()
    w, h, rgb = downscale(*bmp_to_rgb(bmp), max_width)
    return _png_result(w, h, png_encode(w, h, rgb), save_path, {"source": "aurora", "capture": meta})


# ---- Aurora (RGH / Bad Update consoles) ----------------------------------------------------


@tool
def aurora_status() -> dict:
    """Running title, system info, temperatures, memory, SMC, signed-in profiles, DashLaunch and NOVA versions."""
    return _aurora_client().status()


@tool
def aurora_console_keys(confirm: bool = False) -> dict:
    """Read the console's CPU key and DVD key (secrets other tools redact).

    Only call this when the user has explicitly asked for the keys in this conversation; ask first
    otherwise. Requires confirm=true. Do not repeat the keys anywhere the user did not ask for them.
    """
    if not confirm:
        raise PermissionError("the CPU and DVD keys are console secrets; call again with confirm=true only "
                              "after the user explicitly approves reading them")
    return _aurora_client().console_keys()


@tool
def aurora_achievements() -> dict:
    """Achievements of the running title and each signed-in player's unlock state."""
    return _aurora_client().achievements()


@tool
def aurora_launch_title(path: str, executable: str = "default.xex", title_type: int = 0, confirm: bool = False) -> dict:
    """Launch a title through Aurora, e.g. path='Hdd1:\\Games\\MyGame', executable='default.xex'.

    title_type: 0 xex, 1 xbe, 2 xex container (GOD), 3 xbe container, 4 XNA.
    """
    if title_type not in (0, 1, 2, 3, 4):
        raise ValueError("title_type must be 0-4")
    _require(confirm, "Launching a title")
    _aurora_client().launch(path, executable, title_type)
    return {"launched": f"{path.rstrip(chr(92))}\\{executable}"}


@tool
def aurora_pause_title(paused: bool, confirm: bool = False) -> dict:
    """Suspend (paused=true) or resume the running title's main thread."""
    _require(confirm, "Pausing or resuming the title")
    _aurora_client().set_paused(paused)
    return {"paused": paused}


def _xbdm_power(action: str) -> str:
    """Reboot or shut down over XBDM, on a fresh connection.

    A lost connection counts as success for these commands, so a stale cached one would look like it worked.
    """
    cmds = _cmds()
    assert _conn is not None
    _conn.close()
    try:
        return cmds.shutdown() if action == "shutdown" else cmds.reboot(None, None, False, False, False)
    finally:
        _conn.close()


@tool
def aurora_power(action: str, confirm: bool = False) -> dict:
    """Reboot, shut down, or restart Aurora itself, via Aurora's FTP server.

    Aurora's server is down while a game is running. Reboot and shutdown then go through the XBDM plugin
    if it is loaded, and the game loses anything unsaved. restart_aurora has no such fallback.

    action: 'reboot', 'shutdown' or 'restart_aurora'. On a Bad Update console a reboot or shutdown
    removes the exploit until it is run again.
    """
    _require(confirm, f"Power action '{action}'")
    t = _current_target()
    try:
        out = {"result": _aurora_client().power(action), "via": "aurora"}
    except AuroraUnavailable as e:
        if action not in ("reboot", "shutdown") or not t.has_xbdm:
            raise
        out = {"result": _xbdm_power(action), "via": "xbdm", "aurora_error": str(e)}
    if t.variant == "bad_update" and action in ("reboot", "shutdown"):
        out["note"] = "Bad Update is not persistent: rerun the exploit after the console comes back"
    return out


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
def pad_hook_status() -> dict:
    """State of the XenonMCP plugin's input hook on a jailbroken console (installed, calls seen, bound slots)."""
    p = _pad()
    if not isinstance(p, PluginGamepad):
        return {"hook": "not used: this console takes input through devkit XBDM autoinput"}
    return p.status()


@tool
def pad_hook_remove() -> dict:
    """Remove the XenonMCP plugin's input hook, restoring the console's own controller path exactly.

    Use before latency-sensitive play (rhythm games, for example). All virtual pads are released.
    The next pad_bind reinstalls the hook.
    """
    p = _pad()
    if not isinstance(p, PluginGamepad):
        return {"result": "nothing to remove: devkit XBDM autoinput does not hook input"}
    return {"result": p.unhook()}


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


# ---- installs / bulk copies --------------------------------------------------------------

_jobs: dict[str, CopyJob] = {}


@tool
def disc_install(
    folder_name: str,
    games_folder: str = "Hdd:\\Games",
    source: str = "DVD:\\",
    confirm: bool = False,
) -> dict:
    """Copy the root of the disc in the drive (or any console folder given as source) to
    games_folder\\folder_name, as a background job. Returns a job_id; poll copy_status.

    Checks first, and refuses if any fails: folder_name and every file name are valid FATX names
    (no ':' and similar, at most 42 characters), the console drive has room for the whole copy, and
    this PC has room to stage the largest file. Files travel through this PC one at a time
    (XBDM has no console-side copy), and each file's size is verified on the console.
    """
    _require(confirm, "Installing to the console")
    x, c = _session()
    job = plan_copy(c, source, games_folder, folder_name)
    _jobs[job.id] = job
    threading.Thread(target=job.run, args=(c, x.receive_file, x.send_file), daemon=True,
                     name=f"copy-{job.id}").start()
    return {"job_id": job.id, "dest": job.dest, "files": job.total_files,
            "bytes": job.total_bytes, "note": "running in the background; poll copy_status"}


@tool
def copy_status(job_id: str | None = None) -> dict | list:
    """Progress of a disc_install job (percent, throughput, ETA, errors); all jobs when job_id is omitted."""
    if job_id is None:
        return [j.status() for j in _jobs.values()]
    if job_id not in _jobs:
        raise ValueError(f"no job {job_id}")
    return _jobs[job_id].status()


@tool
def copy_cancel(job_id: str) -> dict:
    """Stop a disc_install job after the file in progress. Files already copied stay on the console."""
    if job_id not in _jobs:
        raise ValueError(f"no job {job_id}")
    _jobs[job_id].cancel()
    return {"job_id": job_id, "state": "cancelling"}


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
