# xbdm.dll reverse engineering notes

Target: `xbdm.dll` x64, v2.0.21256.0, SHA-256 `6044aa90d425b6c4ac1f97ade48f96304f5c06d9dbdfda582420bd943ae16c99`.
Tooling: REA 6.7.0 with Ghidra 12.1.4 (static analysis only, no console connected). Addresses below use
Ghidra's image base `0x400000`; subtract it for the RVA.

Confidence tags: **observed** = read directly from code or data. **inferred** = deduced from format strings,
buffer sizes and call shapes. **unknown** = not established yet.

## 1. Headline findings

1. **The 11 `Xcrash*` exports are dead stubs in this build** (observed). Ordinals 169–171 share one body that just
   returns, and ordinals 172–179 share one that returns 0 (looks like success but does nothing). The crash-dump
   section of `TOOLS.md` (§10) cannot be built on them. `IXboxManager::OpenDumpFile` (see §4) is the working route.
2. **The DLL embeds a complete COM object model, "XDevkit"** (observed). There's a 52 KB `TYPELIB` resource with
   `XboxManager`, `XboxConsole`, `IXboxDebugTarget`, `IXboxThread`, `IXboxStackFrame`, `IXboxModule`,
   `IXboxAutomation`, `IXboxExecutableDatabase` and event interfaces. Full dump: [`xdevkit-typelib.txt`](xdevkit-typelib.txt).
   The SDK installer already registered `XboxManager` on this PC (`XenonDebugApi.XenonDebugApi.1`, both registry
   views, pointing at the SDK's own `bin\x64\xbdm.dll`).
3. **COM works from Python with pywin32** (observed with an offline probe). `Dispatch("XenonDebugApi.XenonDebugApi.1")`
   loads, `SystemSymbolServerPath` returns the SDK symsrv path, and `Consoles.Count` returns 0 because no
   consoles are configured in Neighborhood yet. `TranslateError` fails with "Type mismatch" when called late-bound,
   since an HRESULT can't go through `IDispatch`. A makepy or early-bound wrapper, or direct vtable calls, would
   avoid that.
4. **Every undocumented `Dm*` export is a 2–3 instruction thunk** (observed). Each one tail-calls an internal method
   with a global "shared connection" object at `0x496560` as the first argument. The internal methods all have the
   same shape: format a text command, call `DmSendCommand`, parse the `key=value` reply. So almost nothing in this
   DLL needs an internal call. The text command is the real API.

## 2. Unnamed ordinals 1 and 2

Neither ordinal has an internal caller (observed). They are standalone utilities for callers outside the DLL.
Both take the global lock at `0x4965e0` and are not re-entrant with each other.

| Ordinal | Address | Recovered signature | Notes |
| --- | --- | --- | --- |
| 1 | `0x439984` | `int Ordinal1(const BYTE *src, DWORD srcLen, BYTE *dst, DWORD dstCap)` (inferred) | LZ-style **compressor**. Calls `0x439724(src, srcLen, dst, dstCap, elemSize=1, block=0x1000)`. Output starts with a 3-byte little-endian total length, then a 3-byte offset per 4 KB block, then the blocks. Returns the compressed size, -1 on error or when `dst` is too small. Returns 0 when the input is all zeros. `dst = NULL` measures only (inferred). `srcLen` must be under 16 MB. |
| 2 | `0x439a08` | `int Ordinal2(const BYTE *src, DWORD srcLen, BYTE *dst, DWORD dstCap)` (inferred) | Matching **decompressor**. It walks the 3-byte block table and decodes each block with `0x4395ac`: flag-byte literal/match, 4-bit length, 12-bit back-reference. Returns total bytes written, -1 on malformed input. |

What these compress in practice is **unknown**. A round-trip test on the PC needs no console and would confirm
the format before we rely on it.

## 3. Undocumented named exports

All return an XBDM `HRESULT` (`0x02DA0000` = `XBDM_NOERR`, `0x82DA0105` = buffer too small; observed) unless noted.
"List" calls take an in/out element count and fill fixed-size records. They return `0x82DA0105` and the needed
count when the buffer is short (observed).

| Export | Recovered signature | Wire command | Conf. |
| --- | --- | --- | --- |
| `DmGetAvailableXboxes` | `(char *buf, DWORD *cbBuf, DWORD *count, DWORD flags)`; flag `0x100` = network discovery, `0x200` = consoles registered in Neighborhood (registry key `Software\Microsoft\XenonSDK\xbshlext\Consoles`, hive not checked), holding mutex `XenonNeighborhoodMutex` | none (UDP probe + registry) | inferred |
| `DmGetNetAddresses` | `(PDM_CONNECTION, BYTE debugAddr[0x24], BYTE titleAddr[0x24], char *dbgName, DWORD *cchDbgName)`; falls back to `ALTADDR` + `DBGNAME` on old kernels | `GETNETADDRS` | inferred |
| `DmGetDbgHelpPath` | `const void *(void)`: pointer to a static buffer in `.data` | none | char vs wide **unknown** |
| `DmMakeSharedConnection` | `(PDM_CONNECTION)`: promotes a connection to the shared one | none | inferred |
| `DmGetVolumeFileAttributes` | batch stat: `(?records, ?, DWORD count)` | `GETVFATTR COUNT=%d` | record layout **unknown** |
| `DmSendVolumeFile` | batch upload: `(?records, DWORD, DWORD)` | `SENDVFILE COUNT=%d` | record layout **unknown** |
| `DmStartNetEmulation` | `(DWORD port)`; 0 → 731 | `NETEMUSTART PORT=%d` | observed |
| `DmStopNetEmulation` | `(void)` | `NETEMUSTOP` | observed |
| `DmSetNetEmulationData` | `(const DWORD *data)`, `data[0]` = cbSize ≥ 12, `[1]` = port, `[2]` = max reboots | `NETEMUDATA PORT=%d MAXREBOOTS=%d` | inferred |
| `DmGetProfilingStatus` | `(void)` | `capctrl <fixed arg>` | inferred |
| `DmStartSamplingProfiler` | `(LPCSTR name, DWORD interval, DWORD flags)` | `lopctrl start name=%s interval=0x%x flags=0x%x` | inferred |
| `DmStopSamplingProfiler` | `(void)` | `lopctrl stop` | inferred |
| `DmGetSamplingProfilerInfo` | `(DWORD *elapsedTime, DWORD *totalSamples, DWORD *overheadInterval)` | `lopctrl info` | observed |
| `DmGetSockInfo` | `(BYTE records[][0x28], DWORD *count)` | `GETSOCKINFO` | inferred |
| `DmGetXnSecAssocInfo` | `(BYTE records[][0x78], DWORD *count)` | `GETXNSECASSOCINFO` | inferred |
| `DmGetXnKeyInfo` | `(BYTE records[][0x28], DWORD *count)` | `GETXNKEYINFO` | inferred |
| `DmGetXnQosLookupInfo` | `(BYTE records[][0x84], DWORD *count)` | `GETXNQOSLOOKUPINFO` | inferred |
| `DmGetNicStats` | `(DWORD deviceFlags, BYTE stats[0x60])` | `NICSTATS deviceflags=0x%08x` | inferred |
| `DmNetCaptureStart` | `(LPCSTR file, DWORD maxFrameData, DWORD flags, DWORD bufferSize)` | `NETCAP start maxframedata=%u flags=0x%08x buffersize=%u file="%hs"` | inferred (arg order from format) |
| `DmNetCaptureStop` | `(void)` | `NETCAP stop` (inferred) | inferred |
| `DmLoadDebuggerExtension` | `(LPCSTR name, DWORD *moduleHandle)`; loads a module **on the console** | `dbgextld  name=%s` | inferred |
| `DmUnloadDebuggerExtension` | `(DWORD moduleHandle)` | `dbgextld unload module=0x%08x` | inferred |
| `Xcrash*` (11) | stubs, see §1 | — | observed |

Correction to `TOOLS.md`: `DmLoadDebuggerExtension` loads code on the console, not in our process. It is still
risky, but the reason in the "Not exposed" table is wrong.

## 4. Internal functionality not reachable through flat exports

I checked the protocol commands baked into the DLL against the export list:

- `setsystime`: not a standalone call. `DmGetSystemTime` sends it automatically when the console reports its
  clock is unset (`0x82DA0006`), copying the PC's clock (observed, `0x447b74`). `IXboxConsole::SystemTime` is
  writable through COM.
- `magicboot` (`0x452b60`) is the COM `IXboxConsole::Reboot` body. Flags: 1 = WAIT, 4 = COLD, 8 = STOP. It handles
  `FLASH:` paths (observed). The flat `DmReboot`/`DmRebootEx` already cover rebooting.
- `xexfield`, `pdbinfo`, `memtrack`, `fastpipe`, `autoprof`, `KEYXCHG`/`LOCKMODE` are used from COM vtables or
  behind existing exports. `xexfield` is reached only through two vtable slots (`0x405b68`, `0x405bc0`). Which COM
  method those slots are is **unknown**.

What the COM layer adds that the flat API does not:

| Capability | COM entry point |
| --- | --- |
| Stack walking, per-frame registers (GPR/FPR/VMX) and function bounds | `IXboxThread::TopOfStack` → `IXboxStackFrame::NextStackFrame`, `GetRegister*`, `FunctionInfo` |
| Function bounds for any address (from `.pdata`) | `IXboxModule::GetFunctionInfo`, `GetEntryPointAddress` |
| **Crash-dump analysis** (the replacement for the dead `Xcrash*` stubs) | `IXboxManager::OpenDumpFile` → `IXboxDebugTarget` (`IsDump` = true) |
| Write a dump from a live target | `IXboxDebugTarget::WriteDump` |
| Memory writes with I-cache invalidation | `IXboxDebugTarget::SetMemory` + `InvalidateMemoryCache` |
| Debug events as callbacks | `XboxEvents` connection point (`OnStdNotify`, `OnTextNotify`) |
| Console list from Neighborhood | `IXboxManager::Consoles`, `DefaultConsole`, `AddConsole` |
| Executable/symbol database | `IXboxExecutableDatabase` |

## 5. Ways a wrapper could reach this functionality

| Path | Covers | Cost / risk |
| --- | --- | --- |
| **A. ctypes on flat exports** (`Dm*`, ordinals 1/2) | Everything in `TOOLS.md` P1/P2, plus the §3 signatures above | Low. Stable, documented ABI. Undocumented record layouts need a live console to confirm. |
| **B. Raw text commands** via exported `DmOpenConnection`/`DmSendCommand`/`DmReceiveSocketLine` | Any command in the DLL's table, including ones with no export (`setsystime`, `pdbinfo`, `memtrack query`, `NETCAP`…) | Low. Same channel the DLL uses internally. We parse `key=value` replies ourselves. |
| **C. COM (XDevkit)** via pywin32 | Stack walking, function info, dump files, events, Neighborhood | Medium. Needs the SDK's registration, or registration-free activation through `DllGetClassObject`. A few methods need early binding. |
| **D. Call internal functions by address** (`base + RVA`, with the shared object at `0x496560`) | Nothing found so far that A–C can't reach | High. Pinned to this exact SHA-256, breaks on any other build, and crashes the server process on a mistake. |

**Recommendation:** use A for the core tools, B as the generic escape hatch and for the few commands without an
export, and C for stack traces and dump files. Skip D. This analysis found no capability that needs it, so a
"call internal functions" wrapper would add risk without adding reach.

## 6. Still open

- Record layouts for `GETVFATTR`/`SENDVFILE`, `GETSOCKINFO`, the `Xn*` infos and `NICSTATS`. Faster to read
  the console's reply text than to keep decompiling the parsers.
- What ordinals 1 and 2 are used for in practice. A local round-trip test will confirm the format.
- Which COM methods own the `xexfield` vtable slots.
- Whether the repo's `xbdm.dll` can be activated registration-free. The registered server is the SDK copy.

## 7. Screenshots (`DmScreenShot`, `0x449990`)

Observed flow:

1. Send `screenshot`. The reply is binary (`0x02DA0003`).
2. Read one text line with `pitch`, `width`, `height`, `format`, `offsetx`, `offsety`, `framebuffersize`,
   the display width and height, and `colorspace`.
3. Read `framebuffersize` bytes of raw frame buffer.

The DLL then does the hard part on the PC. It accepts GPU formats `0x18280086`/`0x28280086` (linear 8-bit),
`0x18280186`/`0x28280186` (tiled 8-bit) and `0x182801b6`/`0x282801b6` (tiled 10-bit). It untiles tiled buffers
(`0x471888`), applies the colour-space conversion (`0x4474bc`), and resizes to the display size unless the file
name starts with `?` (`0x47a268`).

The output format depends on the file extension:
- `.bmp` → BMP. This **fails for the 10-bit formats**.
- Anything else → an uncompressed 32 bpp DDS (`0x453678`). That is X8R8G8B8 for 8-bit buffers and A2B10G10R10
  for 10-bit ones.

The `screenshot` tool therefore asks `DmScreenShot` for a temporary `.dds` file and converts it to PNG in pure
Python (`imaging.py`). That avoids reimplementing Xenos untiling.

## 8. Gamepad automation (`DmAutomation*`, `0x450d98`–`0x451370`)

Observed command shapes (the user is a slot index from 0 to 3):

| Export | Command | Payload / reply |
| --- | --- | --- |
| `BindController` | `autoinput user=%d bind queuelen=%d` | — |
| `UnbindController`, `ConnectController`, `DisconnectController`, `ClearGamepadQueue` | `autoinput user=%d unbind` / `connect` / `disconnect` / `clearqueue` | — |
| `GetInputProcess` | `autoinput user=%d process` | reply contains `system` or `title` |
| `SetGamepadState` | `autoinput user=%d setpacket` | console answers 204, then 12 bytes `DM_XINPUT_GAMEPAD`, then a final status |
| `QueueGamepadState` | `autoinput user=%d queuepackets count=%d[ timearray][ countarray]` | 204, then count×12 gamepad bytes, then count×4 times in ms and/or count×4 counts; the status line carries `queued=` |
| `QueryGamepadQueue` | `autoinput user=%d queryqueue` | `nQueue`, `nPacket`, `t_remain_ms`, `t_remain_count` |

`DM_XINPUT_GAMEPAD` is sent in PC byte order:
`WORD buttons; BYTE leftTrigger, rightTrigger; SHORT thumbLX, thumbLY, thumbRX, thumbRY`. Button bits come from
xbdm.h: dpad 1/2/4/8, start 0x10, back 0x20, LS 0x40, RS 0x80, LB 0x100, RB 0x200, guide 0x400, bind 0x800,
A 0x1000, B 0x2000, X 0x4000, Y 0x8000.
