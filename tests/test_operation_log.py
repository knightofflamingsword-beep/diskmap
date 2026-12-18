"""Tests for persistent diagnostics written by move operations."""

import os
import stat
import time

import pytest

from diskmap_lib import common, operation_log


def test_move_log_keeps_complete_stderr_and_operation_context(tmp_path):
    log_path = tmp_path / "state" / "diskmap.log"
    stderr_path = tmp_path / "stderr.txt"
    stderr = b"".join(
        f"rsync warning {index:04d}: preserved diagnostic details\n".encode()
        for index in range(600)
    )
    stderr_path.write_bytes(stderr)
    plan = [
        (("Photos",), "disk1", "/mnt/disk1/Photos", True),
        (("Photos",), "disk2", "/mnt/disk2/Photos", True),
    ]

    written = operation_log.append_move_log(
        plan,
        "/mnt/disk1/Archive",
        "nas",
        time.time(),
        23,
        12.5,
        fast=1,
        stderr_path=str(stderr_path),
        error_hint="permission denied | vanished file",
        log_path=str(log_path),
    )

    content = log_path.read_bytes()
    assert written == str(log_path)
    assert stderr in content
    assert b"operation: move" in content
    assert b"host: nas" in content
    assert b"process_exit_code: 23" in content
    assert b"same-filesystem_moves: 1" in content
    assert b"error_hint: permission denied | vanished file" in content
    assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(log_path.parent.stat().st_mode) == 0o700


def test_move_log_rotates_previous_file(tmp_path, monkeypatch):
    log_path = tmp_path / "state" / "diskmap.log"
    monkeypatch.setattr(operation_log, "MAX_LOG_BYTES", 100)

    for index in range(2):
        operation_log.append_move_log(
            [],
            "/dest",
            "",
            time.time(),
            0,
            0.1,
            log_path=str(log_path),
        )

    assert log_path.exists()
    assert (tmp_path / "state" / "diskmap.log.1").exists()


def test_move_log_rejects_symlink_target(tmp_path):
    target = tmp_path / "outside.log"
    target.write_text("do not overwrite")
    link = tmp_path / "state" / "diskmap.log"
    link.parent.mkdir()
    link.symlink_to(target)

    with pytest.raises(OSError, match="небезопасный файл"):
        operation_log.append_move_log(
            [],
            "/dest",
            "",
            time.time(),
            1,
            0.1,
            log_path=str(link),
        )

    assert target.read_text() == "do not overwrite"


def test_error_lines_returns_multiple_relevant_messages(tmp_path):
    stderr_path = tmp_path / "stderr.txt"
    stderr_path.write_text(
        "sending incremental file list\n"
        "rsync: [sender] open failed: Permission denied (13)\n"
        "rsync: recv_generator: vanished file\n"
        "rsync error: some files could not be transferred\n"
        "sent 100 bytes  received 20 bytes\n"
    )

    message = common.error_lines(str(stderr_path), max_lines=4)

    assert "Permission denied" in message
    assert "vanished file" in message
    assert "could not be transferred" in message


def test_start_move_persists_rsync_stderr(tmp_path, monkeypatch):
    import shlex
    import shutil
    import time
    from pathlib import Path

    from diskmap_lib import common
    from diskmap_lib.ops import move as move_ops

    source = tmp_path / "source.bin"
    destination = tmp_path / "destination"
    destination.mkdir()
    source.write_bytes(b"keep-source-on-rsync-error")

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    real_stat = shutil.which("stat")
    assert real_stat
    stat_stub = bin_dir / "stat"
    stat_stub.write_text(
        f"""#!/bin/sh
if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then
  if [ "$4" = {shlex.quote(str(source))} ]; then echo 101; exit 0; fi
  if [ "$4" = {shlex.quote(str(destination))} ]; then echo 202; exit 0; fi
fi
exec {shlex.quote(real_stat)} "$@"
""",
        encoding="utf-8",
    )
    stat_stub.chmod(0o755)
    rsync_stub = bin_dir / "rsync"
    rsync_stub.write_text(
        """#!/bin/sh
printf '__diskmap_rsync_item__>f+++++++++|source.bin\\n'
echo 'rsync: [sender] open failed: Permission denied (13)' >&2
echo 'rsync: recv_generator: vanished file' >&2
exit 23
""",
        encoding="utf-8",
    )
    rsync_stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

    monkeypatch.setattr(move_ops, "verify_sources_mounted", lambda _sources: "")
    plan = [(("source.bin",), "disk1", str(source), False)]
    assert move_ops.start_move(plan, str(destination), create=False, total=1) == ""
    job = next(item for item in common.JOBS if item.get("kind") == "move")

    deadline = time.monotonic() + 5
    while job["state"] == "run" and time.monotonic() < deadline:
        time.sleep(0.01)

    assert job["state"] == "done"
    assert source.read_bytes() == b"keep-source-on-rsync-error"
    log_path = Path(operation_log.LOG_FILE)
    log = log_path.read_text(encoding="utf-8")
    assert "Permission denied" in log
    assert "vanished file" in log
    assert "process_exit_code: 23" in log
    assert "status='moved-rsync'" in log
    assert "itemize='>f+++++++++'" in log
    assert "path='source.bin'" in log
    assert str(source) in log
    assert str(log_path) in move_ops.AUTO_RESCAN[-1]
    assert "Permission denied" in move_ops.AUTO_RESCAN[-1]



def test_error_line_head_reads_from_start_of_large_log(tmp_path):
    log_path = tmp_path / "unzip.log"
    log_path.write_bytes(
        b"unzip: cannot find zipfile directory\n"
        b"archive processing aborted\n"
        + (b"late diagnostic noise\n" * 1000)
    )

    message = common._error_line(str(log_path), limit=8000, head=True)

    assert message.startswith("unzip: cannot find zipfile directory")
    assert "archive processing aborted" in message
    assert "late diagnostic noise" not in message
