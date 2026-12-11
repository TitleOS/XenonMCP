"""Copy a folder tree from one console drive to another, for example a game disc onto the HDD.

XBDM has no console-side copy, so each file is pulled to a staging file on this PC with
DmReceiveFileA, pushed back with DmSendFileA, and its size checked on the console before the
staging file is deleted. Only one file is staged at a time. A disc copy can take over an hour
(DVD reads through XBDM run at a couple of MB/s), so the work runs as a background job that the
caller polls.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .commands import Commands

# FATX (the console's file system) names: at most 42 characters, none of these characters.
FATX_MAX_NAME = 42
FATX_BAD_CHARS = set('"*/:<>?\\|') | {chr(c) for c in range(32)}
CONSOLE_MARGIN = 64 * 1024 * 1024  # leave some room on the console
PC_MARGIN = 256 * 1024 * 1024


def check_fatx_name(name: str) -> None:
    bad = sorted({ch for ch in name if ch in FATX_BAD_CHARS})
    if bad:
        shown = ", ".join(repr(ch) for ch in bad)
        raise ValueError(f"'{name}' has characters FATX does not allow ({shown}); for example use ' - ' instead of ':'")
    if not name.strip() or name != name.strip() or name.endswith("."):
        raise ValueError(f"'{name}' is not a valid FATX name (empty, padded with spaces, or ending in a dot)")
    if len(name) > FATX_MAX_NAME:
        raise ValueError(f"'{name}' is {len(name)} characters; FATX allows at most {FATX_MAX_NAME}")


def join(parent: str, name: str) -> str:
    return parent.rstrip("\\") + "\\" + name


def scan_tree(cmds: Commands, root: str) -> list[tuple[str, str, int]]:
    """[(kind, path relative to root, size)] with directories listed before their contents."""
    out: list[tuple[str, str, int]] = []

    def walk(path: str, rel: str) -> None:
        for e in cmds.list_dir(path):
            child_rel = join(rel, e["name"]) if rel else e["name"]
            if e["directory"]:
                out.append(("dir", child_rel, 0))
                walk(join(path, e["name"]), child_rel)
            else:
                out.append(("file", child_rel, int(e["size"] or 0)))

    walk(root, "")
    return out


@dataclass
class CopyJob:
    source: str
    dest: str
    items: list[tuple[str, str, int]]
    staging_dir: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    state: str = "pending"  # pending, running, done, failed, cancelled
    copied_bytes: int = 0
    copied_files: int = 0
    current: str | None = None
    errors: list[dict] = field(default_factory=list)
    started: float = 0.0
    finished: float = 0.0
    download_s: float = 0.0
    upload_s: float = 0.0
    _cancel: threading.Event = field(default_factory=threading.Event)

    @property
    def total_bytes(self) -> int:
        return sum(s for k, _, s in self.items if k == "file")

    @property
    def total_files(self) -> int:
        return sum(k == "file" for k, _, _ in self.items)

    def status(self) -> dict:
        elapsed = (self.finished or time.time()) - self.started if self.started else 0.0
        rate = self.copied_bytes / elapsed if elapsed > 0 else 0.0
        left = self.total_bytes - self.copied_bytes
        return {
            "job_id": self.id, "state": self.state, "source": self.source, "dest": self.dest,
            "files": f"{self.copied_files}/{self.total_files}",
            "bytes": f"{self.copied_bytes}/{self.total_bytes}",
            "percent": round(100 * self.copied_bytes / self.total_bytes, 1) if self.total_bytes else 100.0,
            "current_file": self.current,
            "elapsed_s": round(elapsed),
            "avg_MBps": round(rate / 1e6, 2),
            "download_MBps": round(self.copied_bytes / self.download_s / 1e6, 2) if self.download_s else None,
            "upload_MBps": round(self.copied_bytes / self.upload_s / 1e6, 2) if self.upload_s else None,
            "eta_s": round(left / rate) if rate and self.state == "running" else None,
            "errors": self.errors[-20:], "error_count": len(self.errors),
        }

    def cancel(self) -> None:
        self._cancel.set()

    def run(self, cmds: Commands, receive: Callable[[str, str], None], send: Callable[[str, str], None]) -> None:
        self.state, self.started = "running", time.time()
        staging = os.path.join(self.staging_dir, f"xenonmcp-copy-{self.id}.bin")
        try:
            self._mkdir(cmds, self.dest)
            for kind, rel, size in self.items:
                if self._cancel.is_set():
                    self.state = "cancelled"
                    return
                dst = join(self.dest, rel)
                if kind == "dir":
                    self._mkdir(cmds, dst)
                    continue
                self.current = rel
                try:
                    a = time.time()
                    receive(staging, join(self.source, rel))
                    b = time.time()
                    got = os.path.getsize(staging)
                    if got != size:
                        raise OSError(f"downloaded {got} bytes, expected {size}")
                    send(staging, dst)
                    c = time.time()
                    on_console = cmds.stat(dst)["size"]
                    if on_console != size:
                        raise OSError(f"console has {on_console} bytes, expected {size}")
                    self.download_s += b - a
                    self.upload_s += c - b
                    self.copied_bytes += size
                    self.copied_files += 1
                except Exception as e:  # noqa: BLE001 - record and keep going; the summary lists every failure
                    self.errors.append({"file": rel, "error": str(e)})
                finally:
                    if os.path.exists(staging):
                        os.remove(staging)
            self.state = "done" if not self.errors else "failed"
        except Exception as e:  # noqa: BLE001
            self.errors.append({"file": None, "error": str(e)})
            self.state = "failed"
        finally:
            self.current = None
            self.finished = time.time()

    @staticmethod
    def _mkdir(cmds: Commands, path: str) -> None:
        try:
            cmds.mkdir(path)
        except Exception as e:  # an existing folder is fine (resuming into it)
            if "exists" not in str(e).lower():
                raise


def plan_copy(cmds: Commands, source: str, dest_parent: str, dest_name: str,
              staging_dir: str | None = None, pc_free: Callable[[str], int] | None = None) -> CopyJob:
    """Validate everything up front and return a job ready to run. Raises ValueError with the reason."""
    check_fatx_name(dest_name)
    items = scan_tree(cmds, source)
    for kind, rel, _ in items:
        for part in rel.split("\\"):
            check_fatx_name(part)
    files = [(rel, s) for k, rel, s in items if k == "file"]
    if not files:
        raise ValueError(f"{source} has no files to copy")
    total = sum(s for _, s in files)
    largest_rel, largest = max(files, key=lambda f: f[1])

    drive = dest_parent.split(":")[0]
    free = cmds.free_space(drive)["free_to_caller"] or 0
    if free < total + CONSOLE_MARGIN:
        raise ValueError(f"{drive}: has {free / 1e9:.2f} GB free; copying needs {(total + CONSOLE_MARGIN) / 1e9:.2f} GB")

    staging_dir = staging_dir or tempfile.gettempdir()
    pc_free_bytes = (pc_free or (lambda p: shutil.disk_usage(p).free))(staging_dir)
    if pc_free_bytes < largest + PC_MARGIN:
        raise ValueError(f"this PC has {pc_free_bytes / 1e9:.2f} GB free in {staging_dir}; staging the largest file "
                         f"({largest_rel}, {largest / 1e9:.2f} GB) needs {(largest + PC_MARGIN) / 1e9:.2f} GB")
    return CopyJob(source=source, dest=join(dest_parent, dest_name), items=items, staging_dir=str(Path(staging_dir)))
