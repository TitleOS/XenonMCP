# XenonMCP

An MCP (Model Context Protocol) server that lets LLMs drive an Xbox 360 development kit through `xbdm.dll`, the Xbox Debug Monitor client library from the Xbox 360 XDK.

> Status: early planning. No server code yet.

## Goal

Expose the XDK debug API as MCP tools so an LLM can inspect and control a devkit: read and write memory, browse and transfer files, take screenshots, manage threads and breakpoints, and send virtual gamepad input.

## Planned stack

- Python 3.11+ (64-bit), loading `xbdm.dll` via `ctypes`
- Function signatures and structs taken from the SDK header `include\win32\xbdm.h`

## xbdm.dll

This repo includes `xbdm.dll` from the Xbox 360 SDK (`bin\x64\xbdm.dll`):

| Field | Value |
| --- | --- |
| Architecture | x64 (PE32+) |
| Version | 2.0.21256.0 |
| Description | Xbox Development Kit API (Xbox 360) |
| Named exports | 177 (`Dm*` and `Xcrash*`) |

Export areas include console connection and info, memory read/write, thread and breakpoint debugging, module and symbol lookup, file system operations, gamepad automation, screenshots, profiling, network capture/emulation and crash dump reading.

`xbdm.dll` is proprietary Microsoft software, included here only because this repository is private.

## License

MPL-2.0 with the Commons Clause, licensor TitleOS. (Does not apply to `xbdm.dll`.)
