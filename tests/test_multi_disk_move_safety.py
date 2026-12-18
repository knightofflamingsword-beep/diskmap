"""Shell-level safety tests for bulk cross-disk move_script batches."""

import os
import shlex
import shutil
import subprocess

import pytest

from diskmap_lib import operations


def run_shell(script, cwd=None):
    return subprocess.run(
        ["sh", "-c", script],
        text=True,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=os.environ.copy(),
        check=False,
    )


def require_rsync():
    if not shutil.which("rsync"):
        pytest.skip("integration test requires rsync")


def stub_stat_devices(monkeypatch, tmp_path, devices, default=None):
    """stat -c %d answers from devices; everything else passes through.

    Forces fast/cross-device branches deterministically on any filesystem.
    """
    real_stat = shutil.which("stat")
    assert real_stat
    bin_dir = tmp_path / "fake-device-bin"
    bin_dir.mkdir(exist_ok=True)
    lines = ["#!/bin/sh", 'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then']
    for path, number in devices.items():
        lines.append(
            f'  if [ "$4" = {shlex.quote(str(path))} ]; '
            f"then echo {number}; exit 0; fi"
        )
    if default is not None:
        lines.append(f"  echo {default}; exit 0")
    lines += ["fi", f'exec {shlex.quote(real_stat)} "$@"']
    stub = bin_dir / "stat"
    stub.write_text("\n".join(lines) + "\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv(
        "PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    )
    return bin_dir


def test_mixed_batch_uses_fast_mv_for_local_disk_and_rsync_for_foreign(
    tmp_path, monkeypatch
):
    """One batch: one copy on the destination disk moves instantly, others use rsync."""
    require_rsync()
    a = tmp_path / "disk-a" / "photos" / "album"
    b = tmp_path / "disk-b" / "photos" / "album"
    c = tmp_path / "disk-c" / "photos" / "album"
    dest = tmp_path / "disk-t" / "archive"
    for index, source in enumerate((a, b, c), start=1):
        (source / "nested").mkdir(parents=True)
        (source / f"root-{index}.txt").write_text(f"root {index}")
        (source / "nested" / f"deep-{index}.txt").write_text(f"deep {index}")
    stub_stat_devices(
        monkeypatch, tmp_path, {a: 202, b: 101, c: 102, dest: 202}
    )

    result = run_shell(operations.move_script(
        [str(a), str(b), str(c)], [str(a), str(b), str(c)],
        str(dest), create=True,
    ))

    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_FAST_ITEM}0" in result.stdout
    assert f"{operations.MOVE_RSYNC_SOURCE}1" in result.stdout
    assert f"{operations.MOVE_RSYNC_SOURCE}2" in result.stdout
    assert f"{operations.MOVE_FAST}1" in result.stdout
    assert f"{operations.MOVE_LEFT}0" in result.stdout
    merged = dest / "album"
    for index in (1, 2, 3):
        assert (merged / f"root-{index}.txt").read_text() == f"root {index}"
        assert (merged / "nested" / f"deep-{index}.txt").read_text() == f"deep {index}"
    assert not a.exists() and not b.exists() and not c.exists()


def test_failed_batch_keeps_sources_and_skips_empty_dir_cleanup(
    tmp_path, monkeypatch
):
    """rsync failure: transferred files move, the rest stays, and source cleanup is skipped."""
    require_rsync()
    a = tmp_path / "disk-a" / "photos" / "album"
    (a / "nested").mkdir(parents=True)
    (a / "one.txt").write_text("A1")
    (a / "nested" / "two.txt").write_text("A2")
    b = tmp_path / "disk-b" / "photos" / "album"  # vanished / unmounted disk
    dest = tmp_path / "disk-t" / "archive"
    stub_stat_devices(
        monkeypatch, tmp_path, {a: 101, b: 102, dest: 202}
    )

    result = run_shell(operations.move_script(
        [str(a), str(b)], [str(a), str(b)], str(dest), create=True,
    ))

    assert result.returncode == 23
    assert str(b.parent) in result.stderr
    assert operations.MOVE_LEFT not in result.stdout
    assert (dest / "album" / "one.txt").read_text() == "A1"
    assert (dest / "album" / "nested" / "two.txt").read_text() == "A2"
    assert not (a / "one.txt").exists()
    # Cleanup must NOT run on failure: the emptied source tree stays visible.
    assert a.is_dir()


@pytest.mark.parametrize("mv_mode", ["fail", "silent-noop"])
def test_fast_path_falls_back_to_rsync_when_mv_lies(
    tmp_path, monkeypatch, mv_mode
):
    """stat claims same device, but mv fails or silently does nothing (exit 0)."""
    require_rsync()
    source = tmp_path / "payload.bin"
    source.write_bytes(b"must-survive")
    dest = tmp_path / "target"
    dest.mkdir()
    bin_dir = stub_stat_devices(monkeypatch, tmp_path, {}, default=77)
    fake_mv = bin_dir / "mv"
    body = "exit 1\n" if mv_mode == "fail" else "exit 0\n"
    fake_mv.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    fake_mv.chmod(0o755)

    result = run_shell(operations.move_script(
        [str(source)], [], str(dest), create=False,
    ))

    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_RSYNC_SOURCE}0" in result.stdout
    assert f"{operations.MOVE_FAST}0" in result.stdout
    assert f"{operations.MOVE_LEFT}0" in result.stdout
    assert (dest / "payload.bin").read_bytes() == b"must-survive"
    assert not source.exists()


def test_fast_move_preserves_inode_and_hardlinks(tmp_path, monkeypatch):
    """Same-filesystem move is a real rename: inode and hardlinks survive."""
    source = tmp_path / "original.bin"
    source.write_bytes(b"payload")
    hardlink = tmp_path / "hardlink.bin"
    os.link(source, hardlink)
    original_inode = source.stat().st_ino
    dest = tmp_path / "target"
    dest.mkdir()
    stub_stat_devices(monkeypatch, tmp_path, {}, default=77)

    result = run_shell(operations.move_script(
        [str(source)], [], str(dest), create=False,
    ))

    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_FAST}1" in result.stdout
    moved = dest / "original.bin"
    assert moved.stat().st_ino == original_inode
    assert hardlink.stat().st_ino == original_inode
    assert not source.exists()


def test_cross_device_move_carries_symlink_without_following_target(
    tmp_path, monkeypatch
):
    require_rsync()
    target = tmp_path / "target.bin"
    target.write_bytes(do_not_touch := b"outside data")
    album = tmp_path / "disk-a" / "album"
    album.mkdir(parents=True)
    (album / "link").symlink_to(target)
    dest = tmp_path / "disk-t" / "archive"
    stub_stat_devices(monkeypatch, tmp_path, {album: 101, dest: 202})

    result = run_shell(operations.move_script(
        [str(album)], [str(album)], str(dest), create=True,
    ))

    assert result.returncode == 0, result.stderr
    moved_link = dest / "album" / "link"
    assert moved_link.is_symlink()
    assert os.readlink(moved_link) == str(target)
    assert target.read_bytes() == do_not_touch
    assert not album.exists()
    assert f"{operations.MOVE_LEFT}0" in result.stdout


def test_cross_device_move_preserves_dangling_symlink(tmp_path, monkeypatch):
    require_rsync()
    album = tmp_path / "disk-a" / "album"
    album.mkdir(parents=True)
    missing = str(tmp_path / "missing.bin")
    (album / "broken").symlink_to(missing)
    dest = tmp_path / "disk-t" / "archive"
    stub_stat_devices(monkeypatch, tmp_path, {album: 101, dest: 202})

    result = run_shell(operations.move_script(
        [str(album)], [str(album)], str(dest), create=True,
    ))

    assert result.returncode == 0, result.stderr
    moved = dest / "album" / "broken"
    assert moved.is_symlink() and not moved.exists()
    assert os.readlink(moved) == missing
    assert not album.exists()
    assert f"{operations.MOVE_LEFT}0" in result.stdout


def test_fast_path_does_not_clobber_dangling_symlink_in_destination(
    tmp_path, monkeypatch
):
    """[ ! -e ] alone would treat a dangling link as free space; -L must guard it."""
    require_rsync()
    source = tmp_path / "clash.txt"
    source.write_text("source data")
    dest = tmp_path / "target"
    dest.mkdir()
    (dest / "clash.txt").symlink_to(str(tmp_path / "nowhere"))
    stub_stat_devices(monkeypatch, tmp_path, {}, default=77)

    result = run_shell(operations.move_script(
        [str(source)], [], str(dest), create=False,
    ))

    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_FAST}0" in result.stdout
    assert f"{operations.MOVE_LEFT}1" in result.stdout
    occupant = dest / "clash.txt"
    assert occupant.is_symlink() and not occupant.exists()
    assert source.read_text() == "source data"


HOSTILE_NAMES = [
    "-rf.txt",
    "a'b\"c.txt",
    "$(touch pwned).txt",
    "semi;colon&pipe|.txt",
    "файл с пробелами.txt",
    "__diskmap_left__7.txt",
]


@pytest.mark.parametrize("name", HOSTILE_NAMES)
@pytest.mark.parametrize("mode", ["fast", "cross"])
def test_hostile_filenames_survive_both_move_paths(
    tmp_path, monkeypatch, name, mode
):
    """Quoting holds for shell-hostile names; no command injection artifacts."""
    if mode == "cross":
        require_rsync()
    source_dir = tmp_path / "src"
    source_dir.mkdir()
    source = source_dir / name
    source.write_text("payload")
    dest = tmp_path / "dest dir's"
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    devices = {} if mode == "fast" else {source: 101, dest: 202}
    stub_stat_devices(
        monkeypatch, tmp_path, devices, default=77 if mode == "fast" else None
    )

    result = run_shell(
        operations.move_script([str(source)], [], str(dest), create=True),
        cwd=cwd,
    )

    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_LEFT}0" in result.stdout
    assert (dest / name).read_text() == "payload"
    assert not source.exists()
    assert list(cwd.iterdir()) == []

# Tests deliberately force device IDs so the fast path is portable across filesystems.


def test_move_reports_leftover_scan_failure_after_rsync_skips_existing_file(
    tmp_path, monkeypatch
):
    """A failed find after rsync must not produce a successful move result."""
    require_rsync()
    source = tmp_path / "disk-a" / "album"
    source.mkdir(parents=True)
    (source / "one.txt").write_text("source")
    destination = tmp_path / "disk-b" / "archive"
    target = destination / source.name
    target.mkdir(parents=True)
    (target / "one.txt").write_text("keep-existing")

    bin_dir = stub_stat_devices(
        monkeypatch, tmp_path, {source: 101, destination: 202}
    )
    fake_find = bin_dir / "find"
    fake_find.write_text(
        '#!/bin/sh\necho "Permission denied while scanning source" >&2\nexit 1\n',
        encoding="utf-8",
    )
    fake_find.chmod(0o755)

    result = run_shell(operations.move_script(
        [str(source)], [], str(destination), create=False,
    ))

    assert result.returncode != 0
    assert "could not inspect remaining source files" in result.stderr
    assert "Permission denied while scanning source" in result.stderr
    assert operations.MOVE_LEFT + "0" in result.stdout
    assert (source / "one.txt").read_text() == "source"
    assert (target / "one.txt").read_text() == "keep-existing"
