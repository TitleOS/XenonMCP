# XenonMCP tool surface (draft for review)

Source: `xbdm.dll` 2.0.21256.0 (x64), 179 exports (177 named + ordinals 1 and 2).

> Implementation note (2026-12-10): the first server builds these tools from XBDM text commands sent over `DmSendCommand`, not from the per-feature exports. See README.md and REVERSING.md.

Signatures come from the SDK's `include\win32\xbdm.h` unless marked **(undocumented)**, meaning
the export exists in the DLL but has no prototype in the header and must be reversed first.

Tiers: **P1** = first cut, **P2** = second pass, **P3** = later / niche, **No** = not exposed.
"Guarded" = destructive or state-changing; the server should require an explicit `confirm`/flag.

## 1. Console selection and info

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `console_list` | `DmGetAvailableXboxes` (undocumented), `DmFindConsole` | P1 |
| `console_select` | `DmSetXboxNameNoRegister`, `DmGetXboxName`, `DmResolveXboxName`, `DmGetAltAddress` | P1 |
| `console_info` | `DmGetNameOfXbox`, `DmGetConsoleType`, `DmGetConsoleFeatures`, `DmGetSystemInfo`, `DmGetSystemTime`, `DmGetDebugMemorySize`, `DmGetConsoleDebugMemoryStatus`, `DmGetAdditionalTitleMemorySetting`, `DmGetPid` | P1 |
| `console_rename` (guarded) | `DmSetXboxName` | P3 |
| `console_reboot` (guarded) | `DmReboot`, `DmRebootEx` (cold/warm/wait/stop, launch XEX with cmdline) | P1 |
| `title_set` | `DmSetTitle`, `DmSetTitleEx` | P2 |
| `config_set` (guarded) | `DmSetConfigValue` | P3 |

## 2. Memory

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `memory_read` (hex / typed) | `DmGetMemory` | P1 |
| `memory_write` (guarded) | `DmSetMemory` | P1 |
| `memory_regions` | `DmWalkCommittedMemory`, `DmCloseCommittedMemory` | P1 |
| `memory_checksum` | `DmGetMemoryChecksum` | P2 |
| `memory_search` (built on `memory_read`) | n/a | P2 |

## 3. Execution control and debugging

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `debug_stop` / `debug_go` | `DmStop`, `DmGo` | P1 |
| `threads_list` | `DmGetThreadList`, `DmGetThreadInfoEx`, `DmIsThreadStopped` | P1 |
| `thread_control` | `DmHaltThread`, `DmContinueThread`, `DmSuspendThread`, `DmResumeThread` | P1 |
| `thread_context_get` / `_set` (set guarded) | `DmGetThreadContext`, `DmSetThreadContext` | P1 / P2 |
| `breakpoint_set` / `_remove` / `_list` | `DmSetBreakpoint`, `DmRemoveBreakpoint`, `DmIsBreakpoint`, `DmSetDataBreakpoint`, `DmSetInitialBreakpoint` | P1 |
| `stop_on` | `DmStopOn` | P2 |
| `debugger_attach` | `DmConnectDebugger`, `DmIsDebuggerPresent` | P2 |
| `events_poll` (buffered notifications: breaks, exceptions, debug strings, module loads) | `DmOpenNotificationSession`, `DmNotify`, `DmRegisterNotificationProcessor`, `DmCloseNotificationSession`, `DmGetEventDeferFlags`, `DmSetEventDeferFlags` | P1 (needs callback design) |
| `crash_dump` (guarded) | `DmCrashDump`, `DmGetDumpMode`, `DmSetDumpMode`, `DmGetDumpSettings`, `DmSetDumpSettings` | P2 |

## 4. Modules and symbols

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `modules_list` | `DmWalkLoadedModules`, `DmCloseLoadedModules` | P1 |
| `module_sections` | `DmWalkModuleSections`, `DmCloseModuleSections` | P1 |
| `xex_info` | `DmGetXbeInfo`, `DmGetXbeInfoEx` | P2 |
| `symbol_lookup` | `DmGetSymbolFromAddress`, `DmGetSourceLineFromAddress`, `DmLoadSymbolsForModule(Ex)`, `DmLoadSymbolsForAllLoadedModules`, `DmUnloadSymbolsForModule`, `DmSetSymbolSearchPath`, `DmGetSystemSymbolServerPathA/W`, `DmFindPdbSignature`, `DmGetDbgHelpPath` (undocumented) | P2 |

## 5. File system

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `fs_drives` | `DmGetDriveList`, `DmGetDiskFreeSpace` | P1 |
| `fs_list` | `DmWalkDir`, `DmCloseDir` | P1 |
| `fs_stat` / `fs_set_attributes` | `DmGetFileAttributes`, `DmSetFileAttributes`, `DmGetVolumeFileAttributes` (undocumented) | P1 / P2 |
| `fs_download` / `fs_upload` | `DmReceiveFileA/W`, `DmSendFileA/W`, `DmSendVolumeFile` (undocumented) | P1 |
| `fs_read` / `fs_write` (partial, for small files) | `DmReadFilePartial`, `DmWriteFilePartial`, `DmSetFileSize` | P1 |
| `fs_mkdir` / `fs_rename` / `fs_delete` (delete guarded) | `DmMkdir`, `DmRenameFile`, `DmDeleteFile` | P1 |

## 6. Input automation

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `pad_connect` / `pad_disconnect` | `DmAutomationConnectController`, `DmAutomationDisconnectController`, `DmAutomationBindController`, `DmAutomationUnbindController`, `DmAutomationGetInputProcess` | P1 |
| `pad_press` (high-level: buttons + hold ms) / `pad_state` | `DmAutomationSetGamepadState`, `DmAutomationQueueGamepadState`, `DmAutomationQueryGamepadQueue`, `DmAutomationClearGamepadQueue` | P1 |
| `profile_default` | `DmAutomationGetUserDefaultProfile`, `DmAutomationSetUserDefaultProfile` | P3 |

## 7. Screen capture

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `screenshot` (returns PNG image content) | `DmScreenShot` | P1 |

## 8. Raw protocol escape hatch

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `xbdm_command` (guarded, raw text command) | `DmOpenConnection`, `DmSendCommand`, `DmReceiveStatusResponse`, `DmReceiveSocketLine`, `DmSendBinary`, `DmReceiveBinary`, `DmCloseConnection`, `DmDedicateConnection`, `DmSetConnectionTimeout`, `DmUseSharedConnection`, `DmMakeSharedConnection` (undocumented), `DmOpenSecureConnection` | P1 |

## 9. Performance, profiling, network (later)

| Area | Exports | Tier |
| --- | --- | --- |
| Perf counters | `DmWalkPerformanceCounters`, `DmCloseCounters`, `DmQueryPerformanceCounter`, `DmEnableGPUCounter`, `DmQueryAllocationTypeName` | P3 |
| Profilers | `DmStartProfiling`, `DmStopProfiling`, `DmAbortProfiling`, `DmSetProfilingOptions`, `DmIsFastCAPEnabled`, `DmGetProfilingStatus`*, `DmStartSamplingProfiler`*, `DmStopSamplingProfiler`*, `DmGetSamplingProfilerInfo`* | P3 |
| PGO | `DmPgoStartDataCollection`, `DmPgoStopDataCollection`, `DmPgoSaveSnapshot`, `DmPgoSetAllocScale` | P3 |
| Network info / capture / emulation | `DmGetNetAddresses`*, `DmGetNicStats`*, `DmGetSockInfo`*, `DmGetXnKeyInfo`*, `DmGetXnQosLookupInfo`*, `DmGetXnSecAssocInfo`*, `DmNetCaptureStart`*, `DmNetCaptureStop`*, `DmStartNetEmulation`*, `DmStopNetEmulation`*, `DmSetNetEmulationData`* | P3 |

\* undocumented

## 10. Offline crash dumps

| MCP tool | Exports | Tier |
| --- | --- | --- |
| `dump_open` / `dump_*` mirrors of memory, threads, modules | `XcrashOpenFile`, `XcrashCloseFile`, `XcrashGetMemory`, `XcrashGetThreadList`, `XcrashGetThreadInfoEx`, `XcrashGetThreadContext`, `XcrashIsThreadStopped`, `XcrashWalkLoadedModules`, `XcrashCloseLoadedModules`, `XcrashWalkModuleSections`, `XcrashCloseModuleSections` (all undocumented) | P2 |

> **Update (REVERSING.md):** in this DLL build every `Xcrash*` export is a no-op stub, so this section cannot be built on them. The working route is the COM `IXboxManager::OpenDumpFile`.

## Not exposed

| Exports | Why |
| --- | --- |
| `DllCanUnloadNow`, `DllGetClassObject`, `DllRegisterServer`, `DllUnregisterServer` | COM plumbing |
| `DmLoadDebuggerExtension`, `DmUnloadDebuggerExtension` (undocumented) | Loads a native module on the console (`dbgextld`); risky for an LLM |
| `DmSetServerName`, `DmTranslateErrorA/W` | Internal helpers (error translation used inside every tool) |
| `DmAddUser`, `DmRemoveUser`, `DmWalkUserList`, `DmCloseUserList`, `DmGetUserAccess`, `DmSetUserAccess`, `DmEnableSecurity`, `DmIsSecurityEnabled`, `DmSetAdminPassword` | Console access-control management; risky for an LLM. Could add later, guarded |
| `DmWSAGetOverlappedResult`, `DmTransmitFile` | Low-level socket helpers |
| Ordinals 1 and 2 (no name) | Unknown; first targets for reverse engineering |

## Undocumented exports to reverse (33 named + 2 ordinals)

`DmGetAvailableXboxes`, `DmGetDbgHelpPath`, `DmGetNetAddresses`, `DmGetNicStats`, `DmGetProfilingStatus`,
`DmGetSamplingProfilerInfo`, `DmGetSockInfo`, `DmGetVolumeFileAttributes`, `DmGetXnKeyInfo`, `DmGetXnQosLookupInfo`,
`DmGetXnSecAssocInfo`, `DmLoadDebuggerExtension`, `DmMakeSharedConnection`, `DmNetCaptureStart`, `DmNetCaptureStop`,
`DmSendVolumeFile`, `DmSetNetEmulationData`, `DmStartNetEmulation`, `DmStartSamplingProfiler`, `DmStopNetEmulation`,
`DmStopSamplingProfiler`, `DmUnloadDebuggerExtension`, and the 11 `Xcrash*` functions, plus ordinals 1 and 2.
