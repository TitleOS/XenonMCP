# XenonMCP

An MCP (Model Context Protocol) server that lets LLMs drive an Xbox 360. It supports two kinds of console:

- **XDK devkits**, through `xbdm.dll`, the Xbox Debug Monitor client library from the Xbox 360 XDK.
- **Jailbroken retail consoles** (RGH/JTAG or Bad Update) running the Aurora dashboard, through Aurora's NOVA
  web API and FTP server. XBDM tools also work on these when the XBDM plugin is loaded.

> Status: first working server. It has 48 tools: 42 over XBDM and 6 over Aurora. All of them are
> unit-tested offline. The read-only tools have also been run against a Bad Update console with the XBDM
> plugin and Aurora.

> If you own an RGH and/or XDK and can test not only the MCP tools but plugin against the consoles, please do so and open a PR with the results.
> This can easily be done with the test_rgh_pr tool for RGH consoles with the plugin loaded through DashLaunch, and test_xdk_pr tool for official or shadowbooted
> XDK consoles. Copy and paste the pre-redated results into a new PR on the GitHub repo named "RGH Test Results" or "XDK Test Results" accordingly. Thanks!

## Running it

```powershell
uv sync
uv run pytest
uv run xenonmcp          # stdio MCP server
```

Register it with Claude Code:

```powershell
claude mcp add xenonmcp -e XENONMCP_CONSOLE=<devkit name or IP> -- uv run --directory C:\Users\username\source\repos\XenonMCP xenonmcp
```

- `XENONMCP_CONSOLE` picks the console at startup. Without it, the model calls `console_select` first.
- `XENONMCP_CONSOLE_KIND` is `xdk` (default) or `jailbroken`. `XENONMCP_VARIANT` is `rgh`, `jtag` or
  `bad_update`. Set `XENONMCP_XBDM_PLUGIN=1` when a jailbroken console also runs the XBDM plugin.
- Aurora logins default to Aurora's stock ones (NOVA `xboxhttp`/`xboxhttp` on port 9999, FTP
  `xboxftp`/`xboxftp` on port 21). Override them with `XENONMCP_NOVA_USER`, `_NOVA_PASSWORD`, `_NOVA_PORT`,
  `_FTP_USER`, `_FTP_PASSWORD` and `_FTP_PORT`. These are environment variables only, so passwords never pass
  through the model.
- `XENONMCP_XBDM_DLL` overrides the DLL path. By default it uses the copy in this repo.
- Every tool that changes console state needs `confirm=true`: memory writes, breakpoints, stop/go, reboot,
  file changes and non-read-only raw commands.

## Design

The tools speak XBDM's text protocol over a private connection (`DmOpenConnection` + `DmSendCommand`). This
is the same way the DLL's own undocumented exports work (see [docs/REVERSING.md](docs/REVERSING.md)). Every
command string comes from the DLL's own command table. File transfer and screenshots use the exported
`DmSendFileA` / `DmReceiveFileA` / `DmScreenShot`, which handle the binary framing and frame-buffer untiling.
Gamepad input sends its 12-byte packets with `DmSendBinary` after the text command.

| Group | Tools |
| --- | --- |
| Screen | `screenshot` (PNG image: `DmScreenShot` over XBDM, see REVERSING.md §7, else Aurora's screen capture) |
| Console | `console_select` (picks `xdk` or `jailbroken`), `console_info` (merges XBDM and Aurora data), `console_sync_time`, `console_reboot`, `console_net_addresses` |
| Execution | `debug_stop`, `debug_go`, `threads_list`, `thread_control`, `thread_is_stopped`, `thread_context` |
| Breakpoints | `breakpoint_set`, `breakpoint_remove`, `breakpoint_check`, `breakpoint_data` |
| Memory | `memory_read`, `memory_write`, `memory_regions` |
| Modules | `modules_list`, `module_sections`, `xex_info` |
| Files | `fs_drives`, `fs_free_space`, `fs_list`, `fs_stat`, `fs_mkdir`, `fs_rename`, `fs_delete`, `fs_download`, `fs_upload` |
| Network | `net_nic_stats`, `net_sockets` |
| Gamepad | `pad_bind`, `pad_release`, `pad_press`, `pad_sequence`, `pad_set_state`, `pad_queue_status`, `pad_queue_clear`, `pad_input_owner` |
| Aurora (jailbroken only) | `aurora_status` (CPU/DVD keys redacted), `aurora_console_keys` (needs `confirm`), `aurora_achievements`, `aurora_launch_title`, `aurora_pause_title`, `aurora_power` |
| Raw | `xbdm_command` (read-only verbs run directly; anything else needs `confirm`) |
| Input hooks (jailbroken + XenonMCP plugin) | `pad_hook_status`, `pad_hook_remove` |

Not built yet: debug event notifications.

## Console plugin (jailbroken consoles)

Jailbroken consoles' XBDM has no `autoinput`, so gamepad input goes through `XenonMCP.xex`, a small
DashLaunch plugin (`plugin/`, build with `plugin\build.ps1` and the XDK). It hooks xam's
`XamInputGetState` and `XamInputGetKeystrokeEx` once the server arms it. `pad_hook_remove` restores
both for latency-sensitive games.

## Goal

Expose the XDK debug API as MCP tools so an LLM can inspect and control a devkit: read and write memory, browse and transfer files, take screenshots, manage threads and breakpoints, and send virtual gamepad input.

## Planned stack

- Python 3.11+ (64-bit), loading `xbdm.dll` via `ctypes`
- Function signatures and structs taken from the SDK header `include\win32\xbdm.h`

## xbdm.dll

This repo includes `xbdm.dll` from the Xbox 360 21256.12 SDK tested against Xbox 360 version 17559. (`bin\x64\xbdm.dll`):

| Field | Value |
| --- | --- |
| Architecture | x64 (PE32+) |
| Version | 2.0.21256.0 |
| Description | Xbox Development Kit API (Xbox 360) |
| Named exports | 177 (`Dm*` and `Xcrash*`) |

Export areas include console connection and info, memory read/write, thread and breakpoint debugging, module and symbol lookup, file system operations, gamepad automation, screenshots, profiling, network capture/emulation and crash dump reading.

`xbdm.dll` is proprietary Microsoft software and all rights are abandoned or otherwise NOT claimed on it. It is provided as a reference tool. Swap the dll with your target version if required. 

## License

MPL-2.0 with the Commons Clause, licensor TitleOS. (Does not apply to `xbdm.dll`.)
