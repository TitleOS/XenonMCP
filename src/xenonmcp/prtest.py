"""Manual console-support reports for pull requests.

Run one of these against your own console, then paste the Markdown it prints into your PR:

    uv run xenonmcp-test-xdk-pr <devkit name or IP>
    uv run xenonmcp-test-rgh-pr <console IP> --variant rgh|jtag|bad_update

These are command-line entry points only; they are deliberately not MCP tools, so a model cannot
start them. By default every check is read-only. --include-writes adds a small file round trip
(upload, read back, delete) in a scratch file and an Aurora screen capture.

The report never contains console secrets or personal data: CPU/DVD keys, serial number, console
ID, XUIDs, gamertags, IP addresses and file names are redacted or reduced to counts.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import socket
import sys
import tempfile
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

REDACT_KEYS = {"cpukey", "dvdkey", "serial", "consoleid", "xuid", "gamertag", "addr", "ip", "ipaddress",
               "macaddress", "mac", "name", "path", "filename"}
IPV4 = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")


def scrub(obj, host: str | None = None):
    """Redact secrets and personal data anywhere in a result."""
    if isinstance(obj, dict):
        return {k: ("[redacted]" if k.lower() in REDACT_KEYS else scrub(v, host)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [scrub(v, host) for v in obj]
    if isinstance(obj, str):
        s = obj.replace(host, "<console>") if host else obj
        return IPV4.sub("<ip>", s)
    return obj


@dataclass
class Check:
    name: str
    status: str = "skip"  # pass / fail / skip
    seconds: float = 0.0
    detail: object = None


@dataclass
class Report:
    title: str
    host: str
    checks: list[Check] = field(default_factory=list)

    def run(self, name: str, fn: Callable[[], object]) -> object:
        c = Check(name)
        t = time.monotonic()
        try:
            c.detail = fn()
            c.status = "pass"
        except Exception as e:  # noqa: BLE001 - the report records every failure
            c.status = "fail"
            c.detail = f"{type(e).__name__}: {e}"
        c.seconds = round(time.monotonic() - t, 2)
        self.checks.append(c)
        return c.detail if c.status == "pass" else None

    def skip(self, name: str, why: str) -> None:
        self.checks.append(Check(name, "skip", 0.0, why))

    def markdown(self) -> str:
        from importlib.metadata import PackageNotFoundError, version

        try:
            ver = version("xenonmcp")
        except PackageNotFoundError:
            ver = "unknown"
        counts = {s: sum(c.status == s for c in self.checks) for s in ("pass", "fail", "skip")}
        lines = [
            f"## {self.title}",
            "",
            f"- Generated: {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
            f"- xenonmcp {ver}, Python {platform.python_version()}, {platform.system()} {platform.release()}",
            f"- Result: {counts['pass']} passed, {counts['fail']} failed, {counts['skip']} skipped",
            "- Secrets, identifiers, IPs and file names are redacted by the tool.",
            "",
            "| Check | Result | Time (s) |",
            "| --- | --- | --- |",
        ]
        icon = {"pass": "pass", "fail": "**FAIL**", "skip": "skipped"}
        lines += [f"| `{c.name}` | {icon[c.status]} | {c.seconds} |" for c in self.checks]
        lines += ["", "<details><summary>Details</summary>", "", "```json"]
        detail = {c.name: scrub(c.detail, self.host) for c in self.checks}
        lines += [json.dumps(detail, indent=2, default=str), "```", "", "</details>"]
        return "\n".join(lines)


def _require_port(host: str, port: int) -> bool:
    if not port_open(host, port):
        raise OSError(f"port {port} is closed")
    return True


def port_open(host: str, port: int, timeout: float = 3.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


# ---- XBDM checks (shared by both console types) -------------------------------------------


def xbdm_checks(rep: Report, host: str, include_writes: bool, scratch_dir: str) -> object | None:
    from .commands import Commands
    from .imaging import dds_to_rgb
    from .xbdm import Connection, Xbdm

    x = rep.run("xbdm.load_dll", Xbdm)
    if x is None:
        return None
    rep.checks[-1].detail = {"dll": x.path.name}
    rep.run("xbdm.select_target", lambda: x.set_target(host))
    conn = Connection(x)
    cmds = Commands(conn.send)

    rep.run("xbdm.help", lambda: {"commands": [l.strip() for l in conn.send("help").lines]})
    rep.run("xbdm.dmversion", lambda: conn.send("dmversion").text)
    rep.run("xbdm.consoletype", lambda: conn.send("consoletype").text)
    rep.run("xbdm.consolefeatures", lambda: conn.send("consolefeatures").text)
    rep.run("xbdm.systeminfo", lambda: conn.send("systeminfo").merged())
    rep.run("xbdm.getpid", lambda: conn.send("getpid").merged())
    rep.run("xbdm.xbeinfo_running", lambda: {"fields": sorted(cmds.xbe_info(None))})
    def systime():
        try:
            return cmds.system_time()
        except Exception as e:  # noqa: BLE001
            if "0x82DA0006" in str(e):  # a freshly booted console has no clock until it is set
                return "clock not set (expected right after boot; console_sync_time fixes it)"
            raise

    rep.run("xbdm.systime", systime)
    threads = rep.run("xbdm.threads", lambda: cmds.threads(detail=True))
    if threads is not None:
        rep.checks[-1].detail = {"count": len(threads), "first_thread_fields": sorted(threads[0]) if threads else []}
    mods = rep.run("xbdm.modules", cmds.modules)
    if mods is not None:
        rep.checks[-1].detail = {"count": len(mods), "modules": [m.get("name") for m in mods]}
        first = mods[0]
        rep.run("xbdm.getmem_module_header", lambda: {
            "module": first.get("name"),
            "starts_with_MZ": cmds.read_memory(first["base"], 16)["hex"].startswith("4d5a")})
        rep.run("xbdm.modsections", lambda: {"count": len(cmds.module_sections(first["name"]))})
    rep.run("xbdm.walkmem", lambda: {"regions": len(cmds.memory_regions())})
    drives = rep.run("xbdm.drivelist", cmds.drives)
    if drives:
        rep.run("xbdm.drivefreespace", lambda: {k: v for k, v in cmds.free_space(drives[0]).items() if k != "raw"})
        rep.run("xbdm.dirlist", lambda: {"entries": len(cmds.list_dir(drives[0] + ":\\"))})
    rep.run("xbdm.altaddr", lambda: bool(conn.send("altaddr").text))

    def shot():
        dds = os.path.join(scratch_dir, "shot.dds")
        x.screenshot(dds)
        data = Path(dds).read_bytes()
        w, h, _ = dds_to_rgb(data)
        import struct
        masks = struct.unpack_from("<4I", data, 4 + 88)
        return {"width": w, "height": h, "channel_masks": [f"0x{m:08x}" for m in masks]}

    rep.run("xbdm.screenshot", shot)

    # autoinput exists on devkit XBDM and is missing from most jailbroken builds (the XenonMCP plugin
    # covers input there), so its absence is recorded as skipped rather than failed.
    before = len(rep.checks)
    rep.run("xbdm.autoinput_queryqueue", lambda: conn.send("autoinput user=0 queryqueue").merged())
    last = rep.checks[before]
    if last.status == "fail" and "does not support" in str(last.detail):
        last.status, last.detail = "skip", "this XBDM has no autoinput command"

    if include_writes and drives:
        drive = next((d for d in drives if d.upper() in ("DEVKIT", "HDD", "HDD1")), drives[0])
        remote = f"{drive}:\\xenonmcp-pr-test.txt"
        payload = b"XenonMCP PR test: There are four lights!"

        def round_trip():
            local = os.path.join(scratch_dir, "up.txt")
            back = os.path.join(scratch_dir, "down.txt")
            Path(local).write_bytes(payload)
            x.send_file(local, remote)
            try:
                x.receive_file(back, remote)
                same = Path(back).read_bytes() == payload
            finally:
                cmds.delete(remote, False)
            return {"drive": drive, "bytes": len(payload), "identical": same}

        rep.run("xbdm.write.file_round_trip", round_trip)
    else:
        rep.skip("xbdm.write.file_round_trip", "read-only run (use --include-writes)")
    return cmds


# ---- entry points ---------------------------------------------------------------------------


def _common_args(desc: str) -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=desc)
    p.add_argument("host", help="console name or IP address")
    p.add_argument("--include-writes", action="store_true",
                   help="also run small, self-cleaning write tests (scratch file round trip, Aurora capture)")
    p.add_argument("--out", help="also write the Markdown report to this file")
    return p


def _finish(rep: Report, out: str | None) -> int:
    md = rep.markdown()
    print(md)
    if out:
        Path(out).write_text(md, encoding="utf-8")
        print(f"\n(report written to {out})", file=sys.stderr)
    return 1 if any(c.status == "fail" for c in rep.checks) else 0


def xdk_main(argv: list[str] | None = None) -> int:
    args = _common_args("Generate an XDK devkit support report for a XenonMCP pull request.").parse_args(argv)
    rep = Report("XenonMCP support report: XDK devkit", args.host)
    rep.run("network.xbdm_port_730", lambda: _require_port(args.host, 730))
    with tempfile.TemporaryDirectory(prefix="xenonmcp-pr-") as tmp:
        try:
            xbdm_checks(rep, args.host, args.include_writes, tmp)
        except Exception:  # noqa: BLE001
            rep.checks.append(Check("internal_error", "fail", 0, traceback.format_exc(limit=3)))
    return _finish(rep, args.out)


def rgh_main(argv: list[str] | None = None) -> int:
    p = _common_args("Generate an RGH/JTAG/Bad Update support report for a XenonMCP pull request.")
    p.add_argument("--variant", choices=["rgh", "jtag", "bad_update"], required=True)
    args = p.parse_args(argv)
    rep = Report(f"XenonMCP support report: jailbroken console ({args.variant})", args.host)

    from .aurora import Aurora, AuroraConfig

    ports = {name: port_open(args.host, port) for name, port in
             (("xbdm_730", 730), ("nova_9999", int(os.environ.get("XENONMCP_NOVA_PORT", 9999))),
              ("ftp_21", int(os.environ.get("XENONMCP_FTP_PORT", 21))))}
    rep.run("network.ports", lambda: ports)

    with tempfile.TemporaryDirectory(prefix="xenonmcp-pr-") as tmp:
        cmds = None
        if ports["xbdm_730"]:
            try:
                cmds = xbdm_checks(rep, args.host, args.include_writes, tmp)
            except Exception:  # noqa: BLE001
                rep.checks.append(Check("internal_error.xbdm", "fail", 0, traceback.format_exc(limit=3)))
        else:
            rep.skip("xbdm", "port 730 closed: XBDM plugin not loaded")

        if cmds is not None:
            from .plugin import PluginGamepad, find_plugin

            found = rep.run("plugin.xenonmcp_detect", lambda: find_plugin(cmds))
            if found:
                rep.checks[-1].detail = {"loaded": True, "mailbox": f"0x{found['mailbox']:08x}"}
                rep.run("plugin.xenonmcp_status", lambda: PluginGamepad(cmds, found["mailbox"]).status())
            elif rep.checks[-1].status == "pass":
                rep.checks[-1].detail = {"loaded": False}

        if ports["nova_9999"]:
            e = os.environ
            a = Aurora(AuroraConfig(
                host=args.host, nova_port=int(e.get("XENONMCP_NOVA_PORT", 9999)),
                nova_user=e.get("XENONMCP_NOVA_USER", "xboxhttp"), nova_password=e.get("XENONMCP_NOVA_PASSWORD", "xboxhttp"),
                ftp_port=int(e.get("XENONMCP_FTP_PORT", 21)),
                ftp_user=e.get("XENONMCP_FTP_USER", "xboxftp"), ftp_password=e.get("XENONMCP_FTP_PASSWORD", "xboxftp")))
            rep.run("aurora.login", a.nova.authenticate)
            for part, path in Aurora.STATUS_PARTS.items():
                if part == "profiles":
                    rep.run("aurora.profiles", lambda: {"slots": len(a.nova.get(path) or []),
                                                         "signed_in": sum(1 for p in (a.nova.get(path) or []) if p.get("signedin"))})
                else:
                    rep.run(f"aurora.{part}", lambda path=path: a.nova.get(path))
            rep.run("aurora.achievements", lambda: {k: len(v) for k, v in a.achievements().items()})
            if args.include_writes:
                def capture():
                    meta, bmp = a.screenshot_bmp()
                    from .aurora import bmp_to_rgb
                    w, h, _ = bmp_to_rgb(bmp)
                    return {"width": w, "height": h, "meta_fields": sorted(meta)}
                rep.run("aurora.write.screen_capture", capture)
            else:
                rep.skip("aurora.write.screen_capture", "read-only run (use --include-writes)")
        else:
            rep.skip("aurora", "NOVA port closed: Aurora/NOVA not running")

        if ports["ftp_21"]:
            def ftp_login():
                import ftplib
                with ftplib.FTP(timeout=10) as f:
                    banner = f.connect(args.host, int(os.environ.get("XENONMCP_FTP_PORT", 21)))
                    f.login(os.environ.get("XENONMCP_FTP_USER", "xboxftp"), os.environ.get("XENONMCP_FTP_PASSWORD", "xboxftp"))
                    return {"banner": banner}
            rep.run("aurora.ftp_login", ftp_login)
        else:
            rep.skip("aurora.ftp_login", "FTP port closed")
    return _finish(rep, args.out)
