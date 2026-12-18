"""Regression tests for mounted-disk, symlink and nested-mount boundaries."""

import json
import os
import subprocess

import pytest

from diskmap_lib import archives, common, tree
from diskmap_lib.ops import delete as delete_ops, move as move_ops


def install_mount_stubs(monkeypatch, tmp_path, disk_root, targets=(), *, mounted=True):
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(exist_ok=True)

    mountpoint = bin_dir / "mountpoint"
    mountpoint.write_text(
        "#!/bin/sh\n"
        '[ "$1" = "-q" ] || exit 2\n'
        "shift\n"
        '[ "$1" = "--" ] && shift\n'
        '[ "$MOUNTPOINT_OK" = "1" ] || exit 1\n'
        '[ "$1" = "$EXPECTED_DISK_ROOT" ]\n',
        encoding="utf-8",
    )
    mountpoint.chmod(0o755)

    awk = bin_dir / "awk"
    awk.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$FAKE_MOUNT_TARGETS"\n',
        encoding="utf-8",
    )
    awk.chmod(0o755)

    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("EXPECTED_DISK_ROOT", str(disk_root))
    monkeypatch.setenv("MOUNTPOINT_OK", "1" if mounted else "0")
    monkeypatch.setenv("FAKE_MOUNT_TARGETS", "\n".join(map(str, targets or [disk_root])))


def test_source_guard_accepts_source_on_mounted_disk(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    folder = disk / "docs"
    folder.mkdir(parents=True)
    source = folder / "readme.txt"
    source.write_text("data")

    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk)

    assert common.verify_sources_mounted([(str(source), "disk1", False)]) == ""


def test_source_guard_rejects_same_device_bind_mount_ancestor(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    bind = disk / "bind"
    bind.mkdir(parents=True)
    source = bind / "secret.txt"
    source.write_text("do not operate through bind mount")

    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk, targets=[disk, bind])

    message = common.verify_sources_mounted([(str(source), "disk1", False)])

    assert "вложенную точку монтирования" in message
    assert source.exists()


def test_source_guard_rejects_directory_containing_nested_mount(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    selected = disk / "photos"
    nested = selected / "external"
    nested.mkdir(parents=True)
    (nested / "data.bin").write_bytes(b"important")

    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk, targets=[disk, nested])

    message = common.verify_sources_mounted([(str(selected), "disk1", True)])

    assert "вложенную точку монтирования" in message


def test_source_guard_rejects_unmounted_source_disk(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    folder = disk / "docs"
    folder.mkdir(parents=True)
    source = folder / "file.txt"
    source.write_text("data")

    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk, mounted=False)

    message = common.verify_sources_mounted([(str(source), "disk1", False)])

    assert "диска «disk1»" in message
    assert source.exists()


def test_delete_refuses_directory_with_nested_mount_before_launch(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    selected = disk / "photos" / "album"
    nested = selected / "bind"
    nested.mkdir(parents=True)
    protected = nested / "keep.bin"
    protected.write_bytes(b"must remain")

    monkeypatch.setattr(delete_ops, "MOUNT", str(mount))
    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk, targets=[disk, nested])
    source_specs = [(str(selected), "disk1", True)]
    guard_message = common.verify_sources_mounted(source_specs)
    assert "вложенную точку монтирования" in guard_message
    monkeypatch.setattr(
        delete_ops, "verify_sources_mounted",
        lambda _sources, **_kwargs: guard_message,
    )
    monkeypatch.setattr(
        delete_ops.subprocess, "Popen",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("delete must not launch through a nested mount")
        ),
    )

    message = delete_ops.start_delete([
        (("photos", "album"), "disk1", str(selected), True)
    ])

    assert "вложенную точку монтирования" in message
    assert protected.read_bytes() == b"must remain"


def test_archive_rejects_destination_symlink_into_selected_source(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    source = disk / "photos"
    source.mkdir(parents=True)
    (source / "one.jpg").write_bytes(b"photo")
    alias = disk / "alias"
    alias.symlink_to(source, target_is_directory=True)
    destination = alias / "backup.tar.gz"

    monkeypatch.setattr(archives, "MOUNT", str(mount))
    monkeypatch.setattr(archives, "SSH_HOST", "")
    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk)

    def run_guard(command, timeout=None):
        result = subprocess.run(
            ["sh", "-c", command], capture_output=True, text=True, check=False
        )
        return result.stdout

    monkeypatch.setattr(archives, "run", run_guard)
    message = archives.create_archive([(str(source), True)], str(destination))

    assert "находится внутри выбранной папки" in message
    assert not destination.exists()
    assert not list(source.glob("*.diskmap.*"))


def test_move_preflight_rejects_destination_symlink_outside_disk(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    disk.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = disk / "alias"
    alias.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(move_ops, "MOUNT", str(mount))
    monkeypatch.setattr(move_ops, "SSH_HOST", "")
    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk)

    with pytest.raises(RuntimeError, match="симлинк"):
        move_ops.move_preflight(str(alias / "inbox"), [])


def test_move_destination_guard_rejects_nested_mount_target(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    nested = disk / "nested"
    nested.mkdir(parents=True)

    monkeypatch.setattr(move_ops, "MOUNT", str(mount))
    monkeypatch.setattr(common, "MOUNT", str(mount))
    install_mount_stubs(monkeypatch, tmp_path, disk, targets=[disk, nested])

    script = "\n".join([
        common.destination_guard_function(),
        f"guard_destination {__import__('shlex').quote(str(disk))} "
        f"{__import__('shlex').quote(str(nested / 'inbox'))} 1",
    ])
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True)

    assert result.returncode == 93


def test_build_tree_prunes_bind_mount_targets_and_uses_xdev(monkeypatch, tmp_path):
    mount = tmp_path / "mnt"
    disk = mount / "disk1"
    nested = disk / "photos" / "bind"
    disk.mkdir(parents=True)
    nested.mkdir(parents=True)

    monkeypatch.setattr(tree, "MOUNT", str(mount))
    monkeypatch.setattr(common, "MOUNT", str(mount))
    monkeypatch.setattr(tree, "get_mounted_disks", lambda: ["disk1"])
    monkeypatch.setattr(tree, "get_mounted_disks", lambda: ["disk1"])
    captured = {}

    def fake_run(command, timeout=common.CMD_TIMEOUT):
        if command.startswith("findmnt --json"):
            return json.dumps({
                "filesystems": [{
                    "target": str(disk),
                    "children": [{"target": str(nested)}],
                }]
            })
        if command.startswith("set -e"):
            captured["find"] = command
            return ""
        if command.startswith("findmnt --noheadings"):
            return "/dev/test"
        raise AssertionError(command)

    monkeypatch.setattr(tree, "run", fake_run)

    tree.build_tree(["photos"])

    assert "-xdev" in captured["find"]
    assert "-prune -o" in captured["find"]
    assert str(nested) in captured["find"]


def test_archive_builder_and_delete_script_use_filesystem_limits(tmp_path):
    archive_script = archives.build_archive_script(
        str(tmp_path), ["source"], str(tmp_path / "backup.tar.gz")
    )
    delete_script = delete_ops.delete_script([str(tmp_path / "source")])

    assert "--one-file-system" in archive_script
    assert "rm --one-file-system -rf --" in delete_script
