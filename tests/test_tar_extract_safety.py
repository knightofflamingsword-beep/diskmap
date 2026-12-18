"""Tar extraction: hostile members, no-overwrite, and worker outcomes."""

import io
import os
import subprocess
import tarfile
import time
import zipfile
from types import SimpleNamespace

import pytest

from diskmap_lib import archives, common


def tar_bytes(members):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for name, data, kind, link in members:
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            ti.type = kind
            ti.linkname = link
            tf.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def run_tar(archive, dest):
    return subprocess.run(
        ["tar", "-x", "-f", str(archive), "-C", str(dest),
         "--no-same-owner", "--skip-old-files"],
        capture_output=True, text=True, check=False,
    )


def test_tar_flags_neutralize_traversal_absolute_and_symlink_attacks(tmp_path):
    """The exact flags diskmap uses must keep every write inside dest."""
    dest = tmp_path / "out"
    dest.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    archive = tmp_path / "hostile.tar"
    archive.write_bytes(tar_bytes([
        ("../escaped.txt", b"evil", tarfile.REGTYPE, ""),
        (str(outside / "abs.txt"), b"evil", tarfile.REGTYPE, ""),
        ("link", b"", tarfile.SYMTYPE, str(outside)),
        ("link/through.txt", b"evil", tarfile.REGTYPE, ""),
        ("ok.txt", b"good", tarfile.REGTYPE, ""),
    ]))

    result = run_tar(archive, dest)

    assert result.returncode != 0
    assert not (tmp_path / "escaped.txt").exists()
    assert list(outside.iterdir()) == []
    assert (dest / "ok.txt").read_bytes() == b"good"


def test_tar_skip_old_files_never_overwrites_existing(tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "keep.txt").write_text("original")
    archive = tmp_path / "good.tar"
    archive.write_bytes(tar_bytes([
        ("keep.txt", b"replacement", tarfile.REGTYPE, ""),
        ("new.txt", b"fresh", tarfile.REGTYPE, ""),
    ]))

    result = run_tar(archive, dest)

    assert result.returncode == 0
    assert (dest / "keep.txt").read_text() == "original"
    assert (dest / "new.txt").read_text() == "fresh"


class InlineThread:
    def __init__(self, target, daemon=False):
        self.target = target

    def start(self):
        self.target()


class FakeTar:
    def __init__(self, rc):
        self.stdin = io.BytesIO()
        self._rc = rc
        self.terminated = False

    def wait(self):
        return self._rc

    def terminate(self):
        self.terminated = True


def fake_tar_popen(monkeypatch, rc):
    tar = FakeTar(rc)
    monkeypatch.setattr(archives.subprocess, "Popen", lambda *a, **k: tar)
    monkeypatch.setattr(archives.threading, "Thread", InlineThread)
    return tar


def test_extract_reports_corrupt_archive_error(tmp_path, monkeypatch):
    archive = tmp_path / "bad.tar"
    archive.write_bytes(b"not a tar archive")
    fake_tar_popen(monkeypatch, rc=2)

    archives.extract(str(archive), "bad.tar", "tar", str(tmp_path / "out"))

    assert common.JOBS[-1]["state"] == "done"
    assert "ошибка распаковки" in common.NOTES[-1]


def test_extract_success_note(tmp_path, monkeypatch):
    archive = tmp_path / "ok.tar"
    archive.write_bytes(tar_bytes([("a.txt", b"data", tarfile.REGTYPE, "")]))
    fake_tar_popen(monkeypatch, rc=0)

    archives.extract(str(archive), "ok.tar", "tar", str(tmp_path / "out"))

    assert common.NOTES[-1].startswith("✔ ok.tar распакован")


def test_extract_cancel_terminates_tar_and_notes(tmp_path, monkeypatch):
    archive = tmp_path / "ok.tar"
    archive.write_bytes(b"payload")
    tar = fake_tar_popen(monkeypatch, rc=0)
    real_read = os.read
    calls = {"n": 0}

    def cancelling_read(fd, size):
        calls["n"] += 1
        if calls["n"] >= 2:
            common.JOBS[-1]["cancel"] = True
            return b""
        return real_read(fd, size)

    monkeypatch.setattr(archives.os, "read", cancelling_read)

    archives.extract(str(archive), "ok.tar", "tar", str(tmp_path / "out"))

    assert tar.terminated
    assert "распаковка отменена" in common.NOTES[-1]


def wait_for_extract_job(job, timeout=5):
    deadline = time.monotonic() + timeout
    while job["state"] == "run" and time.monotonic() < deadline:
        time.sleep(0.01)
    if job["state"] == "run":
        archives.cancel_jobs()
        deadline = time.monotonic() + 2
        while job["state"] == "run" and time.monotonic() < deadline:
            time.sleep(0.01)
    assert job["state"] == "done", "extract worker did not finish"


def test_real_extract_of_corrupt_tar_finishes(tmp_path):
    """Use real tar/stdin plumbing to guard against a worker hang on short input."""
    archive = tmp_path / "bad-real.tar"
    archive.write_bytes(b"not a tar archive")

    message = archives.extract(str(archive), archive.name, "tar", str(tmp_path / "out"))

    assert message.startswith("⏳ распаковываю")
    wait_for_extract_job(common.JOBS[-1])
    assert "ошибка распаковки" in common.NOTES[-1]


def test_extract_via_file_runs_local_zip_worker(tmp_path):
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("nested/item.txt", "payload")
    dest = tmp_path / "out"

    message = archives.extract(str(archive), archive.name, "zip", str(dest))

    assert message.startswith("📦 распаковываю")
    wait_for_extract_job(common.JOBS[-1])
    assert (dest / "nested" / "item.txt").read_text() == "payload"
    assert common.NOTES[-1].startswith("✔ input.zip распакован")


def test_extract_via_file_runs_external_extractor(monkeypatch, tmp_path):
    captured = {}
    process = FakeTar(rc=0)

    def build(archive, dest):
        captured["argv"] = ["fake-extractor", archive, dest]
        return captured["argv"]

    monkeypatch.setattr(archives, "pick_extractor", lambda kind: (build, (0,)))
    monkeypatch.setattr(archives.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(archives.threading, "Thread", InlineThread)

    message = archives.extract_via_file(
        "/remote/bundle.rar", "bundle.rar", "rar", str(tmp_path), 0
    )

    assert message.startswith("📦 распаковываю")
    assert captured["argv"] == ["fake-extractor", "/remote/bundle.rar", str(tmp_path)]
    assert common.NOTES[-1] == f"✔ bundle.rar распакован в {tmp_path}"
