"""Regression and safety tests for rsync command handling."""

from diskmap_lib import operations
from diskmap_lib.ops import transfer as transfer_ops
import shlex
import time

import pytest


@pytest.mark.parametrize(
    ("line", "expected_bytes", "expected_percent"),
    [
        ("    782,448B  63%  113KB/s  0:00:04", 782448, 63),
        ("  1,238,099B 100% 150KB/s 0:00:08 (xfr#5, to-chk=169/396)", 1238099, 100),
        ("  782,448  63%  113KB/s  0:00:04", 782448, 63),
        ("  0B   0%  0B/s  --:--", 0, 0),
    ],
)
def test_rsync_progress_lines_are_parsed(dm, line, expected_bytes, expected_percent):
    match = dm.PROG_RE.match(line)
    assert match is not None
    assert int(match.group(1).replace(",", "")) == expected_bytes
    assert int(match.group(2)) == expected_percent


@pytest.mark.parametrize(
    "line",
    [
        "",
        "sending incremental file list",
        "building file list",
        "sent 1,234 bytes  received 56 bytes",
        "total size is 123,456  speedup is 1.00",
        "ordinary-file-name.bin",
    ],
)
def test_non_progress_lines_are_not_parsed_as_progress(dm, line):
    assert dm.PROG_RE.match(line) is None


def test_rsync_status_line_detection(dm):
    assert dm.is_rsync_status_line("sending incremental file list")
    assert dm.is_rsync_status_line("building file list")
    assert dm.is_rsync_status_line("created directory /tmp/dest")
    assert dm.is_rsync_status_line("sent 100 bytes  received 20 bytes")
    assert not dm.is_rsync_status_line("holiday photo.jpg")


def test_extract_status_shows_bytes_speed_percentage_and_eta(dm):
    dm.JOBS.append({
        "name": "large.bin",
        "cur": "large.bin",
        "done": 500,
        "total": 1000,
        "t0": time.monotonic() - 10,
        "state": "run",
        "phase": "get",
        "kind": "copy",
    })

    status = dm.extract_status(180)

    assert "50%" in status
    assert "500B/1000B" in status
    assert "50B/s" in status
    assert "ETA" in status


def test_copy_argv_uses_local_sources_when_ssh_is_disabled(dm, tmp_path):
    transfer_ops.SSH_HOST = ""
    transfer_ops.RSYNC_OPTS = ["-rlt"]

    argv = dm.copy_argv(["/source/a file.bin"], str(tmp_path / "dest"))

    assert argv[0] == "rsync"
    assert "--info=progress2,name1" in argv
    assert "--ignore-existing" in argv
    assert "--one-file-system" in argv
    separator = argv.index("--")
    assert argv[separator + 1] == "/source/a file.bin"
    assert argv[-1] == str(tmp_path / "dest") + "/"


def test_copy_argv_uses_ssh_for_remote_sources(dm, tmp_path):
    transfer_ops.SSH_HOST = "raspberry"

    argv = dm.copy_argv(["/mnt/disk one/файл.bin"], str(tmp_path / "dest"))

    separator = argv.index("--")
    assert argv[separator + 1] == "raspberry:/mnt/disk one/файл.bin"
    assert "-e" in argv
    assert "ssh" in argv[argv.index("-e") + 1]


@pytest.mark.parametrize(
    "option",
    ["--delete", "--delete-excluded", "--remove-source-files", "--rsync-path=sh"],
)
def test_copy_rejects_dangerous_rsync_options(dm, option):
    assert dm.copy_option_error(["-rlt", option])


def test_move_allows_only_its_intended_source_removal_option(dm):
    assert dm.rsync_option_error(
        ["-rlt", "--remove-source-files"],
        allow_source_removal=True,
        operation="перемещения",
    ) == ""
    assert dm.rsync_option_error(
        ["-rlt", "--delete"],
        allow_source_removal=True,
        operation="перемещения",
    )


def test_copy_target_inside_source_is_detected(dm, tmp_path):
    source = tmp_path / "source"
    source.mkdir()

    assert dm.copy_target_inside_source(str(source), str(source))
    assert dm.copy_target_inside_source(str(source), str(source / "nested"))
    assert not dm.copy_target_inside_source(str(source), str(tmp_path / "elsewhere"))


def test_copy_target_inside_source_detects_symlink_alias(dm, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    alias = tmp_path / "source-alias"
    alias.symlink_to(source, target_is_directory=True)

    assert dm.copy_target_inside_source(str(source), str(alias / "nested"))


@pytest.mark.parametrize(
    ("source", "disk", "allowed"),
    [
        ("/mnt/diskmap-tests/disk1/folder/file.bin", "disk1", True),
        ("/mnt/diskmap-tests/disk1/folder", "disk1", True),
        ("/mnt/diskmap-tests/disk1", "disk1", False),
        ("/mnt/diskmap-tests/disk10/file.bin", "disk1", False),
        ("/mnt/elsewhere/file.bin", "disk1", False),
        ("/mnt/diskmap-tests/disk1/../disk2/file.bin", "disk1", False),
        ("/mnt/diskmap-tests/disk1/file.bin", "../disk1", False),
    ],
)
def test_delete_source_must_stay_inside_selected_disk(dm, source, disk, allowed):
    assert dm.delete_source_allowed(source, disk) is allowed


def test_delete_script_shell_quotes_paths_and_uses_rm_separator(dm):
    source = "/mnt/diskmap-tests/disk1/a file's; $(not-a-command).txt"

    script = dm.delete_script([source])

    assert f"s={shlex.quote(source)}" in script
    assert 'rm --one-file-system -rf -- "$s"' in script
    assert "START 0" in script
    assert "OK 0" in script


def test_status_for_unknown_total_does_not_claim_percentage(dm):
    dm.JOBS.append({
        "name": "unknown-size",
        "cur": "",
        "done": 2048,
        "total": 0,
        "t0": time.monotonic() - 2,
        "state": "run",
        "phase": "get",
        "kind": "copy",
    })

    status = dm.extract_status(160)

    assert "2.0KiB" in status
    assert "%" not in status
