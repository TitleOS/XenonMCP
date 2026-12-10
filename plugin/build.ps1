# Builds XenonMCP.xex (a DashLaunch-loadable system DLL) with the Xbox 360 XDK toolchain.
# Usage: powershell -ExecutionPolicy Bypass -File plugin\build.ps1
$ErrorActionPreference = "Stop"
$xdk = $env:XEDK
if (-not $xdk) { $xdk = "C:\Program Files (x86)\Microsoft Xbox 360 SDK" }
$bin = Join-Path $xdk "bin\win32"
$env:PATH = "$bin;$env:PATH"
$env:INCLUDE = Join-Path $xdk "include\xbox"
$env:LIB = Join-Path $xdk "lib\xbox"

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$out = Join-Path $here "build"
New-Item -ItemType Directory -Force $out | Out-Null
Push-Location $out
try {
    & cl.exe /nologo /c /O2 /GS- /W3 /D_XBOX /DNDEBUG /D_USRDLL /Fo"xenonmcp_plugin.obj" (Join-Path $here "xenonmcp_plugin.cpp")
    if ($LASTEXITCODE) { throw "compile failed" }
    & link.exe /nologo /DLL /OUT:"XenonMCP.exe" /XEX:NO /BASE:0x80E00000 /NODEFAULTLIB:libcmtd.lib `
        xenonmcp_plugin.obj xapilib.lib xboxkrnl.lib libcmt.lib
    if ($LASTEXITCODE) { throw "link failed" }
    $cfg = Join-Path $here "xex.xml"
    & imagexex.exe /nologo /IN:"XenonMCP.exe" /OUT:"XenonMCP.xex" "/CONFIG:$cfg"
    if ($LASTEXITCODE) { throw "imagexex failed" }
    Get-Item "XenonMCP.xex" | Select-Object Name, Length
} finally {
    Pop-Location
}
