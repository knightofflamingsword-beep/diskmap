"""Integration and regression tests for rename, move and rsync recovery."""

import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from diskmap_lib import archives, common, operation_log, operations
from diskmap_lib.ops import copy as copy_ops, move as move_ops, rename as rename_ops


def run_shell(script, *, env=None):
    return subprocess.run(
        ["sh", "-c", script],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        check=False,
    )


def wait_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


# ---------------------------------------------------------------------------
# Массовое переименование
# ---------------------------------------------------------------------------


def test_bulk_from_lines_rejects_changed_line_count():
    paths = [("folder", "one.txt"), ("folder", "two.txt")]

    items, error = operations.bulk_from_lines(paths, ["first.txt"])

    assert items is None
    assert "вместо" in error


def test_bulk_from_lines_strips_editor_crlf_and_keeps_unchanged_rows():
    paths = [("folder", "one.txt"), ("folder", "two.txt")]

    items, error = operations.bulk_from_lines(
        paths, ["renamed.txt\r", "two.txt\r"]
    )

    assert error == ""
    assert items == [(("folder", "one.txt"), "renamed.txt")]


def test_bulk_errors_allows_swap_but_rejects_duplicate_target():
    tree = {"folder": {"alpha.txt": None, "beta.txt": None}}
    swap = [
        (("folder", "alpha.txt"), "beta.txt"),
        (("folder", "beta.txt"), "alpha.txt"),
    ]
    duplicate = [
        (("folder", "alpha.txt"), "shared.txt"),
        (("folder", "beta.txt"), "shared.txt"),
    ]

    assert operations.bulk_errors(swap, tree) == []
    errors = operations.bulk_errors(duplicate, tree)
    assert any("два раза" in error for error in errors)


def test_bulk_script_swaps_two_names_without_losing_contents(tmp_path):
    alpha = tmp_path / "alpha.txt"
    beta = tmp_path / "beta.txt"
    alpha.write_text("alpha contents")
    beta.write_text("beta contents")

    script = operations.bulk_script([
        (str(alpha), str(beta), "0", "1"),
        (str(beta), str(alpha), "1", "1"),
    ])
    result = run_shell(script)

    assert result.returncode == 0, result.stderr
    assert "OK 0" in result.stdout
    assert "OK 1" in result.stdout
    assert alpha.read_text() == "beta contents"
    assert beta.read_text() == "alpha contents"


def test_bulk_script_refuses_occupied_destination_without_touching_sources(tmp_path):
    source = tmp_path / "source.txt"
    destination = tmp_path / "occupied.txt"
    source.write_text("source")
    destination.write_text("keep-existing")

    script = operations.bulk_script([
        (str(source), str(destination), "0", "0"),
    ])
    result = run_shell(script)

    assert result.returncode == 0, result.stderr
    assert "BUSY 0" in result.stdout
    assert source.read_text() == "source"
    assert destination.read_text() == "keep-existing"


def test_apply_renames_swaps_tree_and_all_path_metadata(monkeypatch):
    folder = ("folder",)
    alpha = folder + ("alpha",)
    beta = folder + ("beta",)
    alpha_child = alpha + ("inside.txt",)

    alpha_node = {"inside.txt": None}
    beta_node = None
    tree = {"folder": {"alpha": alpha_node, "beta": beta_node}}
    disks = {alpha: {"disk1"}, alpha_child: {"disk1"}, beta: {"disk2"}}
    sizes = {alpha: 100, alpha_child: 100, beta: 20}
    common.TIMES.update({alpha: (10, 5), alpha_child: (11, 6), beta: (20, 15)})

    monkeypatch.setattr(rename_ops, "run", lambda script: "OK 0\nOK 1\n")
    message, state, changed = operations.apply_renames(
        tree,
        disks,
        sizes,
        [(alpha, "beta"), (beta, "alpha")],
    )

    assert state == "ok"
    assert len(changed) == 2
    assert tree["folder"]["beta"] is alpha_node
    assert tree["folder"]["alpha"] is beta_node
    assert disks[folder + ("beta", "inside.txt")] == {"disk1"}
    assert disks[folder + ("alpha",)] == {"disk2"}
    assert sizes[folder + ("beta",)] == 100
    assert common.TIMES[folder + ("beta",)] == (10, 5)
    assert "переименовано" in message


def test_apply_renames_partial_multi_disk_result_requests_rescan(monkeypatch):
    path = ("folder", "same.txt")
    tree = {"folder": {"same.txt": None}}
    disks = {path: {"disk1", "disk2"}}
    sizes = {path: 12}
    original_tree = {"folder": {"same.txt": None}}

    monkeypatch.setattr(
        rename_ops,
        "run",
        lambda script: "OK 0\nERR 1 disk is unavailable\n",
    )
    message, state, changed = operations.apply_renames(
        tree, disks, sizes, [(path, "renamed.txt")]
    )

    assert state == "rescan"
    assert changed == []
    assert "частично" in message
    assert tree == original_tree
    assert path in disks
    assert path in sizes


def test_apply_renames_transport_failure_requests_rescan(monkeypatch):
    path = ("folder", "same.txt")
    tree = {"folder": {"same.txt": None}}
    disks = {path: {"disk1"}}
    sizes = {path: 12}

    def disconnected(_script):
        raise RuntimeError("ssh connection timed out")

    monkeypatch.setattr(rename_ops, "run", disconnected)
    message, state, changed = operations.apply_renames(
        tree, disks, sizes, [(path, "renamed.txt")]
    )

    assert state == "rescan"
    assert changed == []
    assert "timed out" in message
    assert tree == {"folder": {"same.txt": None}}
    assert path in disks and path in sizes


# ---------------------------------------------------------------------------
# Перемещение между файловыми системами
# ---------------------------------------------------------------------------


def test_move_script_uses_fast_same_filesystem_path(tmp_path):
    source = tmp_path / "source with spaces.txt"
    destination = tmp_path / "destination"
    destination.mkdir()
    source.write_text("payload")

    result = run_shell(
        operations.move_script([str(source)], [], str(destination), create=False)
    )

    moved = destination / source.name
    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_FAST}1" in result.stdout
    assert f"{operations.MOVE_FAST_ITEM}0" in result.stdout
    assert not source.exists()
    assert moved.read_text() == "payload"


def test_fast_directory_move_skips_cleanup_of_missing_original_path(tmp_path):
    source = tmp_path / "source directory"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "file.txt").write_text("payload")

    result = run_shell(
        operations.move_script(
            [str(source)], [str(source)], str(destination), create=False
        )
    )

    moved = destination / source.name
    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_FAST}1" in result.stdout
    assert not source.exists()
    assert (moved / "file.txt").read_text() == "payload"
    assert result.stderr == ""


def install_cross_device_stubs(monkeypatch, tmp_path, source, destination, *, rsync_exit):
    """Force move_script down the cross-device branch without mounting another FS."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    real_stat = shutil.which("stat")
    assert real_stat

    stat_stub = bin_dir / "stat"
    stat_stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then\n'
        f'  if [ "$4" = {shlex.quote(str(source))} ]; then echo 101; exit 0; fi\n'
        f'  if [ "$4" = {shlex.quote(str(destination))} ]; then echo 202; exit 0; fi\n'
        "fi\n"
        f"exec {shlex.quote(real_stat)} \"$@\"\n",
        encoding="utf-8",
    )
    stat_stub.chmod(0o755)

    rsync_log = tmp_path / "rsync-args.txt"
    rsync_stub = bin_dir / "rsync"
    rsync_stub.write_text(
        "#!/bin/sh\n"
        'printf \'%s\\n\' "$@" > "$FAKE_RSYNC_LOG"\n'
        'exit "$FAKE_RSYNC_EXIT"\n',
        encoding="utf-8",
    )
    rsync_stub.chmod(0o755)

    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FAKE_RSYNC_LOG", str(rsync_log))
    monkeypatch.setenv("FAKE_RSYNC_EXIT", str(rsync_exit))
    return rsync_log


def test_cross_device_move_uses_safe_rsync_options_and_keeps_source_on_error(
    tmp_path, monkeypatch
):
    source = tmp_path / "source file.bin"
    destination = tmp_path / "target folder"
    destination.mkdir()
    source.write_bytes(b"do-not-delete-before-transfer-succeeds")
    rsync_log = install_cross_device_stubs(
        monkeypatch, tmp_path, source, destination, rsync_exit=23
    )

    script = operations.move_script(
        [str(source)], [], str(destination), create=False
    )
    result = run_shell(script, env=os.environ.copy())

    assert result.returncode == 23
    assert f"{operations.MOVE_FAST}0" in result.stdout
    assert operations.MOVE_LEFT not in result.stdout
    assert source.read_bytes() == b"do-not-delete-before-transfer-succeeds"

    args = rsync_log.read_text().splitlines()
    assert "--remove-source-files" in args
    assert "--ignore-existing" in args
    assert f"--partial-dir={operations.PARTIAL_DIR}" in args
    assert args[args.index("--") + 1] == str(source)
    assert args[-1] == str(destination) + "/"


def test_cross_device_move_does_not_overwrite_existing_destination(
    tmp_path, monkeypatch
):
    source = tmp_path / "source.txt"
    destination = tmp_path / "dest"
    destination.mkdir()
    occupied = destination / source.name
    source.write_text("source-value")
    occupied.write_text("destination-value")
    rsync_log = install_cross_device_stubs(
        monkeypatch, tmp_path, source, destination, rsync_exit=0
    )

    result = run_shell(
        operations.move_script([str(source)], [], str(destination), create=False),
        env=os.environ.copy(),
    )

    assert result.returncode == 0, result.stderr
    args = rsync_log.read_text().splitlines()
    assert "--ignore-existing" in args
    assert source.read_text() == "source-value"
    assert occupied.read_text() == "destination-value"
    assert f"{operations.MOVE_LEFT}1" in result.stdout


# ---------------------------------------------------------------------------
# Отмена rsync и повторная докачка
# ---------------------------------------------------------------------------


def test_cancelled_copy_keeps_partial_for_next_run(tmp_path, monkeypatch):
    monkeypatch.setattr(copy_ops, "verify_sources_mounted", lambda _sources: "")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "first-attempt-started"
    fake_rsync = bin_dir / "rsync"
    fake_rsync.write_text(
        f"#!{sys.executable}\n"
        "import os, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "separator = args.index('--')\n"
        "sources = args[separator + 1:-1]\n"
        "dest = pathlib.Path(args[-1].rstrip('/'))\n"
        "partial_name = next(a.split('=', 1)[1] for a in args "
        "if a.startswith('--partial-dir='))\n"
        "partial_dir = dest / partial_name\n"
        "partial_dir.mkdir(parents=True, exist_ok=True)\n"
        "mode = os.environ.get('FAKE_RSYNC_MODE', 'block')\n"
        "for source in sources:\n"
        "    partial = partial_dir / pathlib.Path(source).name\n"
        "    final = dest / pathlib.Path(source).name\n"
        "    if mode == 'block':\n"
        "        partial.write_bytes(b'partial-')\n"
        "        pathlib.Path(os.environ['FAKE_RSYNC_MARKER']).write_text('started')\n"
        "        print('8B  50%  1MB/s  0:00:01', flush=True)\n"
        "        time.sleep(30)\n"
        "    else:\n"
        "        if not partial.exists():\n"
        "            raise SystemExit('partial file was not preserved')\n"
        "        with partial.open('ab') as stream:\n"
        "            stream.write(b'complete')\n"
        "        os.replace(partial, final)\n"
        "        print('16B 100%  1MB/s  0:00:00', flush=True)\n",
        encoding="utf-8",
    )
    fake_rsync.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FAKE_RSYNC_MARKER", str(marker))
    monkeypatch.setenv("FAKE_RSYNC_MODE", "block")

    destination = tmp_path / "download"
    plan = [(("file.bin",), "disk1", "/mnt/disk1/file.bin", False)]

    assert operations.start_copy(plan, str(destination), total=16) == ""
    job = next(job for job in common.JOBS if job.get("kind") == "copy")
    assert wait_until(marker.exists), "fake rsync did not start"

    assert archives.cancel_jobs() == 1
    assert wait_until(lambda: job["state"] == "done"), "copy worker did not finish"

    partial = destination / operations.PARTIAL_DIR / "file.bin"
    final = destination / "file.bin"
    assert partial.read_bytes() == b"partial-"
    assert not final.exists()
    assert any("копирование отменено" in note for note in common.NOTES)
    assert job["cancel"] is True

    # The same request is retried. The fake rsync models --partial-dir by
    # completing the preserved partial instead of starting from byte zero.
    monkeypatch.setenv("FAKE_RSYNC_MODE", "complete")
    assert operations.start_copy(plan, str(destination), total=16) == ""
    retry_job = next(
        job for job in common.JOBS
        if job.get("kind") == "copy" and job["state"] == "run"
    )
    assert wait_until(lambda: retry_job["state"] == "done")
    assert final.read_bytes() == b"partial-complete"
    assert not partial.exists()
    assert any("✔ скопировано" in note for note in common.NOTES)



def test_cross_device_move_with_removed_source_has_clean_stderr_and_success_log(
    tmp_path, monkeypatch
):
    source = tmp_path / "source file.bin"
    destination = tmp_path / "target folder"
    destination.mkdir()
    source.write_bytes(b"payload")
    install_cross_device_stubs(
        monkeypatch, tmp_path, source, destination, rsync_exit=0
    )

    rsync_stub = tmp_path / "fake-bin" / "rsync"
    rsync_stub.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, shutil, sys\n"
        "args = sys.argv[1:]\n"
        "separator = args.index('--')\n"
        "sources = args[separator + 1:-1]\n"
        "destination = pathlib.Path(args[-1].rstrip('/'))\n"
        "out_format = next(a.split('=', 1)[1] for a in args "
        "if a.startswith('--out-format='))\n"
        "for raw_source in sources:\n"
        "    source = pathlib.Path(raw_source)\n"
        "    shutil.copy2(source, destination / source.name)\n"
        "    source.unlink()\n"
        "    print(out_format.replace('%i', '>f+++++++++').replace('%n%L', source.name), "
        "flush=True)\n",
        encoding="utf-8",
    )
    rsync_stub.chmod(0o755)

    plan = [((source.name,), "disk1", str(source), False)]
    monkeypatch.setattr(move_ops, "verify_sources_mounted", lambda _sources: "")
    assert operations.start_move(plan, str(destination), create=False, total=7) == ""
    job = next(item for item in common.JOBS if item.get("kind") == "move")
    assert wait_until(lambda: job["state"] == "done"), "move worker did not finish"

    moved = destination / source.name
    assert not source.exists()
    assert moved.read_bytes() == b"payload"
    assert operations.AUTO_RESCAN
    assert "✔ перемещено" in operations.AUTO_RESCAN[-1]
    assert "[лог:" not in operations.AUTO_RESCAN[-1]

    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "result: success" in log
    assert "(stderr empty)" in log
    assert "No such file or directory" not in log


def test_apply_renames_limits_escaped_ssh_payload(monkeypatch):
    items = []
    disks = {}
    for index in range(60):
        old = f"{index:03d}" + "'" * 180
        new = f"renamed-{index:03d}" + "'" * 180
        path = ("folder", old)
        items.append((path, new))
        disks[path] = {"disk1"}

    pairs, _labels = operations.bulk_pairs(items, disks)
    script = operations.bulk_script(pairs)
    assert len(script.encode("utf-8", "surrogateescape")) < rename_ops.BULK_MAX
    assert common.run_payload_size(script, ssh_host="nas") > rename_ops.BULK_MAX

    monkeypatch.setattr(rename_ops, "SSH_HOST", "nas")
    called = []

    def unexpected_run(command):
        called.append(command)
        raise AssertionError("oversized SSH command must be rejected before run()")

    monkeypatch.setattr(rename_ops, "run", unexpected_run)
    message, state, changed = rename_ops.apply_renames({}, disks, {}, items)

    assert state == "fail"
    assert changed == []
    assert "слишком много имён" in message
    assert "байт команды" in message
    assert called == []
