"""start_move worker outcomes: partial, failure, cancel, launch/log errors."""

import io
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from diskmap_lib import archives, common, operation_log
from diskmap_lib.ops import move as move_ops

from test_multi_disk_move_safety import stub_stat_devices


class InlineThread:
    def __init__(self, target, daemon):
        self.target = target

    def start(self):
        self.target()


def fake_process(monkeypatch, output, rc=0, on_wait=None, popen=None):
    read_fd, write_fd = os.pipe()
    os.write(write_fd, output)
    os.close(write_fd)

    def wait():
        if on_wait is not None:
            return on_wait()
        return rc

    process = SimpleNamespace(stdout=os.fdopen(read_fd, "rb"), wait=wait)

    def default_popen(argv, **kwargs):
        return process

    monkeypatch.setattr(
        move_ops.subprocess, "Popen", popen or default_popen
    )
    monkeypatch.setattr(move_ops.threading, "Thread", InlineThread)
    return process


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


PLAN = [
    (("photos", "album"), "disk-a", "/mnt/diskmap-tests/disk-a/photos/album", True),
    (("photos", "album"), "disk-b", "/mnt/diskmap-tests/disk-b/photos/album", True),
]
DEST = "/mnt/diskmap-tests/disk-t/archive"


@pytest.fixture(autouse=True)
def mock_source_mount_preflight(monkeypatch):
    monkeypatch.setattr(move_ops, "verify_sources_mounted", lambda _sources: "")


def test_worker_reports_left_files_and_logs_per_item_actions(monkeypatch):
    fake_process(monkeypatch, (
        b"__diskmap_fast_item__0\n"
        b"__diskmap_rsync_source__1\n"
        b"__diskmap_rsync_item__>f+++++++++|album/one.txt\n"
        b"__diskmap_fast__1\n"
        b"__diskmap_left__1\n"
    ))

    assert move_ops.start_move(PLAN, DEST, False, 0) == ""

    note = common.AUTO_RESCAN[-1]
    assert "осталось файлов: 1" in note
    assert "мгновенно: 1" in note
    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "result: partial" in log
    assert "status='moved-fast'" in log
    assert f"destination='{DEST}/album'" in log
    assert "status='queued-rsync'" in log
    assert "status='moved-rsync'" in log
    assert "remaining_files_reported_by_rsync: 1" in log


def test_worker_failure_keeps_stderr_in_note_and_log(tmp_path, monkeypatch):
    errpath = tmp_path / "stderr.log"
    errf = open(errpath, "wb")
    monkeypatch.setattr(move_ops, "temp_log", lambda _p: (errf, str(errpath)))

    def popen(argv, **kwargs):
        errf.write(b"rsync: [sender] open failed: Permission denied (13)\n")
        errf.flush()
        return PROCESS

    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"__diskmap_rsync_source__0\n")
    os.close(write_fd)
    PROCESS = SimpleNamespace(stdout=os.fdopen(read_fd, "rb"), wait=lambda: 23)
    monkeypatch.setattr(move_ops.subprocess, "Popen", popen)
    monkeypatch.setattr(move_ops.threading, "Thread", InlineThread)

    assert move_ops.start_move(PLAN, DEST, False, 0) == ""

    note = common.AUTO_RESCAN[-1]
    assert "завершилось с кодом 23" in note
    assert "Permission denied" in note
    assert "[лог:" in note
    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "result: error" in log
    assert "process_exit_code: 23" in log
    assert "Permission denied" in log
    assert not errpath.exists()


def test_worker_cancel_is_reported_and_logged(monkeypatch):
    def on_wait():
        job = next(j for j in common.JOBS if j.get("kind") == "move")
        job["cancel"] = True
        return -15

    fake_process(monkeypatch, b"__diskmap_rsync_source__0\n", on_wait=on_wait)

    assert move_ops.start_move(PLAN, DEST, False, 0) == ""

    assert "■ перемещение отменено" in common.AUTO_RESCAN[-1]
    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "result: cancelled" in log
    assert "cancelled: true" in log


def test_launch_failure_is_logged_and_temp_file_removed(tmp_path, monkeypatch):
    errpath = tmp_path / "launch-stderr.log"
    errf = open(errpath, "wb")
    monkeypatch.setattr(move_ops, "temp_log", lambda _p: (errf, str(errpath)))

    def popen(argv, **kwargs):
        raise OSError("нет ssh")

    monkeypatch.setattr(move_ops.subprocess, "Popen", popen)

    result = move_ops.start_move(PLAN, DEST, False, 0)

    assert result.startswith("не удалось запустить")
    assert not any(j.get("kind") == "move" for j in common.JOBS)
    assert not errpath.exists()
    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "result: launch-error" in log
    assert "process_exit_code: not-started" in log
    assert "launch_error: нет ssh" in log


def test_log_failure_does_not_break_the_result_note(monkeypatch):
    fake_process(monkeypatch, b"__diskmap_left__0\n")

    def broken_log(*args, **kwargs):
        raise OSError("диск полон")

    monkeypatch.setattr(move_ops, "append_move_log", broken_log)

    assert move_ops.start_move(PLAN, DEST, False, 0) == ""
    assert "не удалось записать лог" in common.AUTO_RESCAN[-1]


def test_worker_ignores_malformed_and_out_of_range_markers(monkeypatch):
    fake_process(monkeypatch, (
        b"__diskmap_fast_item__99\n"
        b"__diskmap_fast_item__x\n"
        b"__diskmap_rsync_source__-1\n"
        b"__diskmap_rsync_source__abc\n"
        b"__diskmap_rsync_item__no-separator\n"
        b"__diskmap_rsync_item__>f+++++++++|__diskmap_left__5.txt\n"
        b"__diskmap_left__xyz\n"
        b"__diskmap_fast__nan\n"
    ))

    assert move_ops.start_move(PLAN, DEST, False, 0) == ""

    note = common.AUTO_RESCAN[-1]
    assert note.startswith("✔ перемещено")
    assert "осталось" not in note
    job = next(j for j in common.JOBS if j.get("kind") == "move")
    assert job["fast"] == 0
    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "result: success" in log
    assert "remaining_files_reported_by_rsync: unknown" in log
    # Marker-looking filenames are prefixed as rsync item records, not counters.
    assert "path='__diskmap_left__5.txt'" in log


def test_cancelled_multi_disk_move_keeps_untransferred_sources(
    tmp_path, monkeypatch
):
    """Real subprocess + SIGTERM: the second disk's file must stay untouched."""
    src1 = tmp_path / "disk1" / "a.bin"
    src2 = tmp_path / "disk2" / "b.bin"
    src1.parent.mkdir()
    src2.parent.mkdir()
    src1.write_bytes(b"first")
    src2.write_bytes(b"second")
    dest = tmp_path / "target"
    dest.mkdir()
    bin_dir = stub_stat_devices(
        monkeypatch, tmp_path, {src1: 101, src2: 102, dest: 202}
    )
    marker = tmp_path / "started"
    fake = bin_dir / "rsync"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "sep = args.index('--')\n"
        "sources = args[sep + 1:-1]\n"
        "dest = pathlib.Path(args[-1].rstrip('/'))\n"
        "first = pathlib.Path(sources[0])\n"
        "(dest / first.name).write_bytes(first.read_bytes())\n"
        "first.unlink()\n"
        "pathlib.Path(os.environ['FAKE_MOVE_MARKER']).write_text('started')\n"
        "print('8B  50%  1MB/s  0:00:01', flush=True)\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    monkeypatch.setenv("FAKE_MOVE_MARKER", str(marker))

    plan = [
        (("a.bin",), "disk1", str(src1), False),
        (("b.bin",), "disk2", str(src2), False),
    ]
    assert move_ops.start_move(plan, str(dest), False, 0) == ""
    job = next(j for j in common.JOBS if j.get("kind") == "move")
    assert wait_until(marker.exists), "fake rsync did not start"

    assert archives.cancel_jobs() == 1
    assert wait_until(lambda: job["state"] == "done")

    assert (dest / "a.bin").read_bytes() == b"first"
    assert not src1.exists()
    assert src2.read_bytes() == b"second"
    assert not (dest / "b.bin").exists()
    assert "■ перемещение отменено" in common.AUTO_RESCAN[-1]
    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "cancelled: true" in log
    assert "result: cancelled" in log
