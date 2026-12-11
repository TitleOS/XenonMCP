import os

import pytest

from xenonmcp.install import CopyJob, check_fatx_name, plan_copy


class FakeDrives:
    """Console file system in memory: {path: size} for files, set of dirs."""

    def __init__(self, files, free=10**12):
        self.files = dict(files)
        self.dirs = {"DVD:", "Hdd:\\Games"}
        for p in files:
            parts = p.split("\\")
            for i in range(1, len(parts)):
                self.dirs.add("\\".join(parts[:i]))
        self.free = free
        self.made = []

    def list_dir(self, path):
        path = path.rstrip("\\")
        out = []
        for d in sorted(self.dirs):
            if d.rsplit("\\", 1)[0] == path and "\\" in d:
                out.append({"name": d.rsplit("\\", 1)[1], "size": 0, "directory": True})
        for f, size in sorted(self.files.items()):
            if f.rsplit("\\", 1)[0] == path:
                out.append({"name": f.rsplit("\\", 1)[1], "size": size, "directory": False})
        return out

    def free_space(self, drive):
        return {"free_to_caller": self.free}

    def mkdir(self, path):
        if path in self.dirs:
            raise RuntimeError("0x82DA0010: File already exists")
        self.dirs.add(path)
        self.made.append(path)

    def stat(self, path):
        return {"size": self.files[path]}

    # transfer callbacks
    def receive(self, local, remote):
        with open(local, "wb") as f:
            f.write(b"x" * self.files[remote])

    def send(self, local, remote):
        self.files[remote] = os.path.getsize(local)


DISC = {"DVD:\\default.xex": 10, "DVD:\\zone\\a.ff": 30, "DVD:\\zone\\b.ff": 20}


def test_fatx_names():
    check_fatx_name("Call of Duty - Modern Warfare 3")
    with pytest.raises(ValueError, match="':'"):
        check_fatx_name("Call of Duty: Modern Warfare 3")
    with pytest.raises(ValueError, match="42"):
        check_fatx_name("x" * 43)


def test_plan_checks_console_and_pc_space(tmp_path):
    with pytest.raises(ValueError, match="Hdd: has"):
        plan_copy(FakeDrives(DISC, free=10), "DVD:\\", "Hdd:\\Games", "Game", staging_dir=str(tmp_path))
    with pytest.raises(ValueError, match="this PC has"):
        plan_copy(FakeDrives(DISC), "DVD:\\", "Hdd:\\Games", "Game", staging_dir=str(tmp_path), pc_free=lambda p: 5)
    job = plan_copy(FakeDrives(DISC), "DVD:\\", "Hdd:\\Games", "Game", staging_dir=str(tmp_path))
    assert (job.total_files, job.total_bytes, job.dest) == (3, 60, "Hdd:\\Games\\Game")


def test_copy_job_copies_verifies_and_cleans_up(tmp_path):
    fs = FakeDrives(DISC)
    job = plan_copy(fs, "DVD:\\", "Hdd:\\Games", "Game", staging_dir=str(tmp_path))
    job.run(fs, fs.receive, fs.send)
    st = job.status()
    assert st["state"] == "done" and st["files"] == "3/3" and st["percent"] == 100.0
    assert fs.files["Hdd:\\Games\\Game\\zone\\a.ff"] == 30
    assert "Hdd:\\Games\\Game\\zone" in fs.made
    assert list(tmp_path.iterdir()) == []  # staging file removed


def test_copy_job_reports_size_mismatch(tmp_path):
    fs = FakeDrives(DISC)
    job = plan_copy(fs, "DVD:\\", "Hdd:\\Games", "Game", staging_dir=str(tmp_path))
    job.run(fs, fs.receive, lambda local, remote: fs.files.__setitem__(remote, 1))
    assert job.state == "failed" and job.status()["error_count"] == 3


def test_cancel_stops_before_next_file(tmp_path):
    fs = FakeDrives(DISC)
    job = plan_copy(fs, "DVD:\\", "Hdd:\\Games", "Game", staging_dir=str(tmp_path))
    job.cancel()
    job.run(fs, fs.receive, fs.send)
    assert job.state == "cancelled" and job.copied_files == 0
