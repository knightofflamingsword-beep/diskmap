"""Black-box test of the background copy worker with a fake rsync executable."""

from diskmap_lib import operations
from diskmap_lib.ops import transfer as transfer_ops
import os
import sys
import time

import pytest

from diskmap_lib import common
from diskmap_lib.ops import copy as copy_ops

def test_start_copy_updates_progress_from_rsync_output(dm, tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_rsync = bin_dir / "rsync"
    fake_rsync.write_text(
        "#!" + sys.executable + "\n"
        "import sys, time\n"
        "samples = [(100, 10), (500, 50), (900, 90)]\n"
        "for byte_count, percent in samples:\n"
        "    sys.stdout.write(f' {byte_count:,}B {percent}% 1.0MB/s 0:00:01' + chr(13))\n"
        "    sys.stdout.flush()\n"
        "    time.sleep(0.15)\n"
    )
    fake_rsync.chmod(0o755)
    monkeypatch.setenv(
        "PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    )
    transfer_ops.SSH_HOST = ""
    monkeypatch.setattr(copy_ops, "verify_sources_mounted", lambda _sources: "")

    destination = tmp_path / "destination"
    plan = [
        (("large.bin",), "disk1", str(tmp_path / "source.bin"), False)
    ]

    assert dm.start_copy(plan, str(destination), 1000) == ""
    job = dm.JOBS[-1]
    seen = []
    deadline = time.monotonic() + 5

    while time.monotonic() < deadline and job["state"] == "run":
        if job["done"]:
            seen.append(job["done"])
        time.sleep(0.02)

    assert job["state"] == "done"
    assert seen
    assert max(seen) >= 500
    assert job["done"] == 900
    assert any("скопировано" in note for note in dm.NOTES)
    assert destination.is_dir()


# ---------------------------------------------------------------------------
# Copy destination safety and worker outcomes
# ---------------------------------------------------------------------------


def test_copy_target_inside_source_rejects_source_and_descendant(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    nested = source / "nested"
    nested.mkdir()

    assert copy_ops.copy_target_inside_source(source, source)
    assert copy_ops.copy_target_inside_source(source, nested)
    assert not copy_ops.copy_target_inside_source(source, tmp_path / "sibling")


def test_copy_target_inside_source_resolves_symlinked_destination_parent(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(tmp_path, target_is_directory=True)

    destination = alias / "source" / "new-copy"

    assert copy_ops.copy_target_inside_source(source, destination)


@pytest.mark.parametrize(
    ("returncode", "expected", "forbidden"),
    [
        (24, "часть файлов исчезла", "копирование: rsync код"),
        (23, "rsync код 23", "✔ скопировано"),
    ],
)
def test_copy_worker_reports_rsync_partial_and_error_results(
    tmp_path, monkeypatch, returncode, expected, forbidden
):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_rsync = bin_dir / "rsync"
    fake_rsync.write_text(
        "#!/bin/sh\n"
        f"exit {returncode}\n",
        encoding="utf-8",
    )
    fake_rsync.chmod(0o755)
    monkeypatch.setenv(
        "PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    )
    transfer_ops.SSH_HOST = ""
    monkeypatch.setattr(copy_ops, "verify_sources_mounted", lambda _sources: "")

    destination = tmp_path / "destination"
    plan = [
        (("file.bin",), "disk1", str(tmp_path / "source.bin"), False)
    ]

    assert copy_ops.start_copy(plan, str(destination), 100) == ""
    job = common.JOBS[-1]
    deadline = time.monotonic() + 5
    while job["state"] == "run" and time.monotonic() < deadline:
        time.sleep(0.01)

    assert job["state"] == "done"
    note = common.NOTES[-1]
    assert expected in note
    assert forbidden not in note


def test_copy_worker_does_not_report_success_when_rsync_cannot_start(
    tmp_path, monkeypatch
):
    empty_path = tmp_path / "empty-bin"
    empty_path.mkdir()
    monkeypatch.setenv("PATH", str(empty_path))
    transfer_ops.SSH_HOST = ""
    monkeypatch.setattr(copy_ops, "verify_sources_mounted", lambda _sources: "")

    plan = [
        (("file.bin",), "disk1", str(tmp_path / "source.bin"), False)
    ]
    assert copy_ops.start_copy(plan, str(tmp_path / "destination"), 100) == ""
    job = common.JOBS[-1]
    deadline = time.monotonic() + 5
    while job["state"] == "run" and time.monotonic() < deadline:
        time.sleep(0.01)

    assert job["state"] == "done"
    assert "не удалось запустить" in common.NOTES[-1]
    assert "✔ скопировано" not in common.NOTES[-1]
