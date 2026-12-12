"""Client for Aurora's remote interfaces on RGH / Bad Update consoles.

Aurora's NOVA plugin serves a REST API (default port 9999, JWT from ``POST /authenticate``, default
login xboxhttp/xboxhttp). Aurora's FTP server (port 21, xboxftp/xboxftp) accepts ``SITE REBOOT``,
``SITE SHUTDOWN`` and ``SITE RESTART``. Endpoints follow the MIT-licensed ``xbox360-nova`` client
(github.com/hudsonbrendon/xbox360-nova); field names are whatever NOVA returns, passed through as is.
Standard library only.
"""

from __future__ import annotations

import ftplib
import json
import struct
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

TIMEOUT = 10.0


class AuroraError(Exception):
    pass


@dataclass
class AuroraConfig:
    host: str
    nova_port: int = 9999
    nova_user: str = "xboxhttp"
    nova_password: str = "xboxhttp"
    ftp_port: int = 21
    ftp_user: str = "xboxftp"
    ftp_password: str = "xboxftp"


class NovaClient:
    def __init__(self, cfg: AuroraConfig, opener=urllib.request.urlopen):
        self.cfg = cfg
        self.base = f"http://{cfg.host}:{cfg.nova_port}"
        self._token: str | None = None
        self._open = opener
        self._lock = threading.Lock()

    def _raw(self, method: str, path: str, params: dict | None, form: dict | None, auth: bool):
        url = self.base + path + (("?" + urllib.parse.urlencode(params)) if params else "")
        body = urllib.parse.urlencode(form).encode() if form is not None else None
        req = urllib.request.Request(url, data=body, method=method)
        if body is not None:
            req.add_header("Content-Type", "application/x-www-form-urlencoded")
        if auth:
            req.add_header("Authorization", f"Bearer {self._token}")
        return self._open(req, timeout=TIMEOUT)

    def authenticate(self) -> None:
        try:
            with self._raw("POST", "/authenticate", None,
                           {"username": self.cfg.nova_user, "password": self.cfg.nova_password}, False) as r:
                token = json.loads(r.read() or b"{}").get("token")
        except urllib.error.HTTPError as e:
            raise AuroraError("NOVA rejected the login (check XENONMCP_NOVA_USER / _PASSWORD)" if e.code == 401
                              else f"NOVA login failed: HTTP {e.code}") from e
        except (urllib.error.URLError, OSError) as e:
            raise AuroraError(f"cannot reach Aurora NOVA at {self.base}: {e}") from e
        if not token:
            raise AuroraError("NOVA login returned no token")
        self._token = token

    def request(self, method: str, path: str, params: dict | None = None, form: dict | None = None) -> bytes:
        """Authenticated request, logging in again once on 401. Returns the raw body (b'' for 204)."""
        with self._lock:
            if self._token is None:
                self.authenticate()
            for attempt in (0, 1):
                try:
                    with self._raw(method, path, params, form, True) as r:
                        return r.read() if r.status != 204 else b""
                except urllib.error.HTTPError as e:
                    if e.code == 401 and attempt == 0:
                        self.authenticate()
                        continue
                    if e.code == 404:
                        raise AuroraError(f"NOVA has no {path} (older NOVA/Aurora build?)") from e
                    raise AuroraError(f"NOVA {method} {path} failed: HTTP {e.code}") from e
                except (urllib.error.URLError, OSError) as e:
                    raise AuroraError(f"cannot reach Aurora NOVA at {self.base}: {e}") from e
            raise AuroraError("NOVA authentication failed after retry")

    def get(self, path: str, params: dict | None = None):
        body = self.request("GET", path, params)
        return json.loads(body) if body.strip() else None

    def post(self, path: str, form: dict) -> None:
        self.request("POST", path, form=form)


class AuroraUnavailable(AuroraError):
    """Aurora did not carry out the command (not running, or it refused), so another route is safe to try."""


FTP_SITE_COMMANDS = {"reboot": "REBOOT", "shutdown": "SHUTDOWN", "restart_aurora": "RESTART"}


def ftp_site(cfg: AuroraConfig, action: str) -> str:
    if action not in FTP_SITE_COMMANDS:
        raise ValueError(f"action must be one of {sorted(FTP_SITE_COMMANDS)}")
    sent = False
    try:
        with ftplib.FTP(timeout=TIMEOUT) as ftp:
            ftp.connect(cfg.host, cfg.ftp_port)
            ftp.login(cfg.ftp_user, cfg.ftp_password)
            sent = True
            return ftp.sendcmd(f"SITE {FTP_SITE_COMMANDS[action]}")
    except (ftplib.all_errors) as e:  # type: ignore[misc]
        # A reboot/shutdown can drop the link before the reply; report it, don't hide it. Once the command
        # is sent, only an FTP error reply proves that it did not run.
        refused = isinstance(e, (ftplib.error_perm, ftplib.error_temp))
        kind = AuroraUnavailable if refused or not sent else AuroraError
        raise kind(f"Aurora FTP SITE {FTP_SITE_COMMANDS[action]} failed: {e}") from e


SECRET_FIELDS = {"cpukey", "dvdkey"}  # per-console keys NOVA's /system returns in clear text


def redact(obj):
    """Replace console secrets (CPU key, DVD key) wherever they appear in a NOVA reply."""
    if isinstance(obj, dict):
        return {k: ("[redacted]" if k.lower() in SECRET_FIELDS else redact(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj]
    return obj


class Aurora:
    """High-level operations over NOVA + FTP."""

    STATUS_PARTS = {
        "title": "/title", "system": "/system", "temperature": "/temperature", "memory": "/memory",
        "smc": "/smc", "profiles": "/profile", "dashlaunch": "/dashlaunch", "plugin": "/plugin",
    }

    def __init__(self, cfg: AuroraConfig, nova: NovaClient | None = None):
        self.cfg = cfg
        self.nova = nova or NovaClient(cfg)

    def status(self) -> dict:
        out: dict = {}
        for key, path in self.STATUS_PARTS.items():
            try:
                out[key] = redact(self.nova.get(path))
            except AuroraError as e:
                out[key] = {"error": str(e)}
        return out

    def console_keys(self) -> dict:
        """The console's CPU key and DVD key, unredacted, from NOVA's /system."""
        sysinfo = self.nova.get("/system") or {}
        return {"serial": sysinfo.get("serial"), "consoleid": sysinfo.get("consoleid"),
                "cpukey": sysinfo.get("cpukey"), "dvdkey": sysinfo.get("dvdkey")}

    def achievements(self) -> dict:
        return {"achievements": self.nova.get("/achievement") or [],
                "player_progress": self.nova.get("/achievement/player") or []}

    def launch(self, path: str, executable: str, title_type: int) -> None:
        self.nova.post("/title/launch", {"exec": executable, "path": path, "type": str(title_type)})

    def set_paused(self, paused: bool) -> None:
        self.nova.post("/thread/state", {"suspend": "1" if paused else "0"})

    def screenshot_bmp(self) -> tuple[dict, bytes]:
        """Trigger a capture, then download the newest stored capture (Aurora saves BMPs)."""
        meta = self.nova.get("/screencapture/meta") or {}
        name = meta.get("filename") if isinstance(meta, dict) else None
        if not name:
            caps = self.nova.get("/screencapture/meta/list") or []
            if not caps:
                raise AuroraError("Aurora took no screen capture (is a title running?)")
            name = max(caps, key=lambda c: c.get("timestamp", "")).get("filename")
        data = self.nova.request("GET", "/image/screencapture", params={"uuid": name})
        return {"filename": name, **(meta if isinstance(meta, dict) else {})}, data

    def power(self, action: str) -> str:
        return ftp_site(self.cfg, action)


def bmp_to_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Decode an uncompressed 24/32 bpp BMP (either row order) to packed RGB8."""
    if data[:2] != b"BM":
        raise ValueError("not a BMP file")
    offset = struct.unpack_from("<I", data, 10)[0]
    width, height, _planes, bpp, compression = struct.unpack_from("<iiHHI", data, 18)
    if bpp not in (24, 32) or compression not in (0, 3):
        raise ValueError(f"unsupported BMP ({bpp} bpp, compression {compression})")
    bottom_up = height > 0
    height = abs(height)
    bytes_pp = bpp // 8
    stride = (width * bytes_pp + 3) & ~3
    out = bytearray(width * height * 3)
    for y in range(height):
        src_row = (height - 1 - y) if bottom_up else y
        row = data[offset + src_row * stride : offset + src_row * stride + width * bytes_pp]
        o = y * width * 3
        out[o + 0 : o + width * 3 : 3] = row[2::bytes_pp]
        out[o + 1 : o + width * 3 : 3] = row[1::bytes_pp]
        out[o + 2 : o + width * 3 : 3] = row[0::bytes_pp]
    return width, height, bytes(out)
