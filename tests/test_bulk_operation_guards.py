"""Planner-level guards for bulk delete/move/copy and rename rollback."""

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from diskmap_lib import common, tree
from diskmap_lib.ops import copy as copy_ops
from diskmap_lib.ops import delete as delete_ops
from diskmap_lib.ops import files as files_ops
from diskmap_lib.ops import move as move_ops
from diskmap_lib.ops import rename as rename_ops
from diskmap_lib.ops import transfer as transfer_ops


# ---------------------------------------------------------------------------
# delete_items: plan every disk copy, confirmation, and refusals
# ---------------------------------------------------------------------------


def capture_delete(monkeypatch, confirmed=True):
    captured = {}

    def confirm(_stdscr, lines, question):
        captured["lines"] = lines
        captured["question"] = question
        return confirmed

    def start(plan):
        captured["plan"] = plan
        return ""

    monkeypatch.setattr(delete_ops, "confirm_lines", confirm)
    monkeypatch.setattr(delete_ops, "start_delete", start)
    return captured


def test_delete_items_plans_every_disk_copy_and_warns(monkeypatch):
    path = ("docs", "report.txt")
    tree = {"docs": {"report.txt": None}}
    disks = {path: {"disk2", "disk1"}}
    captured = capture_delete(monkeypatch)

    result = delete_ops.delete_items(None, tree, disks, {path: 100}, [path])

    assert result == ""
    assert captured["plan"] == [
        (path, "disk1", "/mnt/diskmap-tests/disk1/docs/report.txt", False),
        (path, "disk2", "/mnt/diskmap-tests/disk2/docs/report.txt", False),
    ]
    joined = "\n".join(captured["lines"])
    assert "УДАЛЕНИЕ БЕЗВОЗВРАТНОЕ" in joined
    assert "физических копий: 2" in joined
    assert "удалим копии со всех дисков: disk1, disk2" in joined
    assert "1 объектов / 2 копий" in captured["question"]


def test_delete_items_cancel_starts_nothing(monkeypatch):
    path = ("docs", "report.txt")
    captured = capture_delete(monkeypatch, confirmed=False)

    result = delete_ops.delete_items(
        None, {"docs": {"report.txt": None}}, {path: {"disk1"}}, {}, [path]
    )

    assert result == "удаление отменено"
    assert "plan" not in captured


def test_delete_items_rejects_top_level_disk_directory(monkeypatch):
    captured = capture_delete(monkeypatch)
    result = delete_ops.delete_items(
        None, {"disk1": {"f.txt": None}},
        {("disk1",): {"disk1"}}, {}, [("disk1",)],
    )
    assert result == "верхнюю папку диска удалять нельзя"
    assert "plan" not in captured


def test_delete_items_requires_a_disk(monkeypatch):
    path = ("docs", "report.txt")
    captured = capture_delete(monkeypatch)
    result = delete_ops.delete_items(
        None, {"docs": {"report.txt": None}}, {path: set()}, {}, [path]
    )
    assert "не найден диск" in result
    assert "plan" not in captured


def test_delete_items_collapses_nested_selection(monkeypatch):
    folder = ("docs", "album")
    child = folder + ("a.txt",)
    tree = {"docs": {"album": {"a.txt": None}}}
    disks = {folder: {"disk1", "disk2"}, child: {"disk1"}}
    captured = capture_delete(monkeypatch)

    delete_ops.delete_items(None, tree, disks, {}, [folder, child])

    assert len(captured["plan"]) == 2
    assert all(path == folder for path, _, _, _ in captured["plan"])


def test_delete_items_rejects_control_characters(monkeypatch):
    path = ("docs", "bad\tname.txt")
    tree = {"docs": {"bad\tname.txt": None}}
    captured = capture_delete(monkeypatch)

    result = delete_ops.delete_items(None, tree, {path: {"disk1"}}, {}, [path])

    assert "табы или переводы строк" in result
    assert "plan" not in captured


def test_delete_script_removes_symlinks_not_their_targets(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    (target / "keep.txt").write_text("keep")
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    dangling = tmp_path / "dangling"
    dangling.symlink_to(str(tmp_path / "nowhere"))
    missing = tmp_path / "missing"

    result = subprocess.run(
        ["sh", "-c", delete_ops.delete_script(
            [str(link), str(missing), str(dangling)]
        )],
        text=True, capture_output=True, check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "OK 0" in result.stdout
    assert "MISS 1" in result.stdout
    assert "OK 2" in result.stdout
    assert not link.is_symlink()
    assert not dangling.is_symlink()
    assert (target / "keep.txt").read_text() == "keep"


# ---------------------------------------------------------------------------
# move_items: space calculation, fast moves, and operation locks
# ---------------------------------------------------------------------------


def configure_move(monkeypatch, entered, info=None):
    captured = {}
    preflight_info = info or {"rsync": True, "dir": True, "free": None, "exists": []}
    monkeypatch.setattr(move_ops, "prompt_edit",
                        lambda *a, **k: entered)

    def preflight(dest, names):
        captured["preflight"] = (dest, names)
        return dict(preflight_info)

    def confirm(_stdscr, lines, question):
        captured["lines"] = lines
        return True

    def start(plan, dest, create, total):
        captured["started"] = (plan, dest, create, total)
        return "started"

    monkeypatch.setattr(move_ops, "move_preflight", preflight)
    monkeypatch.setattr(move_ops, "confirm_lines", confirm)
    monkeypatch.setattr(move_ops, "start_move", start)
    return captured


def test_move_space_check_counts_only_foreign_disk_copies(monkeypatch):
    local = ("media", "local.bin")
    foreign = ("media", "foreign.bin")
    tree = {"media": {"local.bin": None, "foreign.bin": None}}
    disks = {local: {"disk1"}, foreign: {"disk2"}}
    sizes = {local: 10_000, foreign: 1_000}
    captured = configure_move(
        monkeypatch, "../../disk1/inbox",
        info={"rsync": True, "dir": True, "free": 2_000, "exists": []},
    )

    result = move_ops.move_items(None, tree, disks, sizes, [local, foreign])

    assert result == "started"
    plan, dest, create, total = captured["started"]
    assert total == 1_000  # fast mv is excluded from the rsync progress total
    assert "места" not in "\n".join(captured["lines"])
    assert any(line.startswith("⚡ local.bin") for line in captured["lines"])


def test_move_existing_name_on_destination_disk_is_not_fast(monkeypatch):
    path = ("media", "clip.mp4")
    tree = {"media": {"clip.mp4": None}}
    captured = configure_move(
        monkeypatch, "../../disk1/inbox",
        info={"rsync": True, "dir": True, "free": 1_000_000, "exists": [0]},
    )

    result = move_ops.move_items(None, tree, {path: {"disk1"}}, {path: 8192}, [path])

    assert result == "started"
    assert captured["started"][3] == 8192
    joined = "\n".join(captured["lines"])
    assert "сливаем без перезаписи" in joined
    assert "⚡" not in joined


def test_move_skips_only_copies_already_in_destination(monkeypatch):
    path = ("photos", "one.jpg")
    tree = {"photos": {"one.jpg": None}}
    disks = {path: {"disk1", "disk2"}}
    captured = configure_move(monkeypatch, ".")

    result = move_ops.move_items(None, tree, disks, {path: 10}, [path])

    assert result == "started"
    plan = captured["started"][0]
    assert plan == [(path, "disk2", "/mnt/diskmap-tests/disk2/photos/one.jpg", False)]
    assert "пропущено: 1" in "\n".join(captured["lines"])


@pytest.mark.parametrize(
    ("kind", "fragment"),
    [
        ("move", "перемещение уже идёт"),
        ("copy", "идёт копирование"),
        ("delete", "идёт удаление"),
    ],
)
def test_move_items_blocks_while_other_operations_run(monkeypatch, kind, fragment):
    captured = configure_move(monkeypatch, "archive")
    common.JOBS.append({"state": "run", "kind": kind})
    path = ("docs", "a.txt")

    result = move_ops.move_items(
        None, {"docs": {"a.txt": None}}, {path: {"disk1"}}, {}, [path]
    )

    assert fragment in result
    assert "started" not in captured


def test_move_items_rejects_dangerous_global_rsync_options(monkeypatch):
    captured = configure_move(monkeypatch, "archive")
    monkeypatch.setattr(transfer_ops, "RSYNC_OPTS", ["-rlt", "--delete"])
    path = ("docs", "a.txt")

    result = move_ops.move_items(
        None, {"docs": {"a.txt": None}}, {path: {"disk1"}}, {}, [path]
    )

    assert "опасные опции rsync" in result
    assert "started" not in captured


# ---------------------------------------------------------------------------
# copy_items: files use one disk; directories use all copies
# ---------------------------------------------------------------------------


def test_copy_items_file_uses_min_disk_directory_uses_all(tmp_path, monkeypatch):
    file_path = ("media", "clip.mp4")
    folder = ("photos", "album")
    tree = {"media": {"clip.mp4": None}, "photos": {"album": {"x.jpg": None}}}
    disks = {file_path: {"disk2", "disk1"}, folder: {"disk1", "disk2"}}
    captured = {}
    monkeypatch.setattr(copy_ops.shutil, "which", lambda _n: "/usr/bin/rsync")
    monkeypatch.setattr(copy_ops, "prompt_edit",
                        lambda *a, **k: str(tmp_path / "out"))

    def confirm(_stdscr, lines, question):
        captured["lines"] = lines
        return True

    def start(plan, dest, total):
        captured["started"] = (plan, dest, total)
        return ""

    monkeypatch.setattr(copy_ops, "confirm_lines", confirm)
    monkeypatch.setattr(copy_ops, "start_copy", start)

    result = copy_ops.copy_items(
        None, tree, disks, {file_path: 100, folder: 100}, [file_path, folder]
    )

    assert result == ""
    plan, dest, total = captured["started"]
    assert plan == [
        (file_path, "disk1", "/mnt/diskmap-tests/disk1/media/clip.mp4", False),
        (folder, "disk1", "/mnt/diskmap-tests/disk1/photos/album", True),
        (folder, "disk2", "/mnt/diskmap-tests/disk2/photos/album", True),
    ]
    assert total == 0  # multi-source: don't show a misleading percentage
    assert "берём только с disk1" in "\n".join(captured["lines"])


# ---------------------------------------------------------------------------
# Bulk rename: real-shell rollback of phase 2 after mv failure
# ---------------------------------------------------------------------------


def test_bulk_swap_rolls_back_when_final_mv_fails(tmp_path, monkeypatch):
    mount = tmp_path / "mnt"
    folder = mount / "disk1" / "folder"
    folder.mkdir(parents=True)
    alpha = folder / "alpha.txt"
    beta = folder / "beta.txt"
    alpha.write_text("alpha data")
    beta.write_text("beta data")
    monkeypatch.setattr(common, "MOUNT", str(mount))
    monkeypatch.setattr(rename_ops, "MOUNT", str(mount))

    real_mv = shutil.which("mv")
    assert real_mv
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fail_mark = tmp_path / "mv-failed-once"
    mv_stub = bin_dir / "mv"
    mv_stub.write_text(
        "#!/bin/sh\n"
        'dest=""\n'
        'for a in "$@"; do dest=$a; done\n'
        'case "$dest" in\n'
        "  */beta.txt)\n"
        '    case "$*" in\n'
        "      *.diskmap-*)\n"
        '        if [ ! -e "$FAIL_MARK" ]; then\n'
        '          : > "$FAIL_MARK"\n'
        '          echo "mv: simulated failure" >&2\n'
        "          exit 1\n"
        "        fi\n"
        "        ;;\n"
        "    esac\n"
        "    ;;\n"
        "esac\n"
        f"exec {shlex.quote(real_mv)} \"$@\"\n",
        encoding="utf-8",
    )
    mv_stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FAIL_MARK", str(fail_mark))

    tree = {"folder": {"alpha.txt": None, "beta.txt": None}}
    a_path = ("folder", "alpha.txt")
    b_path = ("folder", "beta.txt")
    disks = {a_path: {"disk1"}, b_path: {"disk1"}}

    message, state, changed = rename_ops.apply_renames(
        tree, disks, {}, [(a_path, "beta.txt"), (b_path, "alpha.txt")]
    )

    assert state == "fail"
    assert changed == []
    assert alpha.read_text() == "alpha data"
    assert beta.read_text() == "beta data"
    assert "откат не удался" not in message
    assert list(folder.glob("*.diskmap-*")) == []
    assert tree == {"folder": {"alpha.txt": None, "beta.txt": None}}


@pytest.mark.parametrize(
    "selected",
    [
        ("photos", "X"),
        ("photos",),
    ],
    ids=["conflicting-object", "parent-directory"],
)
def test_delete_items_rejects_file_directory_type_conflicts(monkeypatch, selected):
    conflict = ("photos", "X")
    common.TYPE_CONFLICTS[conflict] = {
        "files": {"disk-file"},
        "directories": {"disk-directory"},
    }
    tree_data = {"photos": {"X": {"inside.txt": None}}}
    disks = {
        ("photos",): {"disk-directory"},
        conflict: {"disk-file", "disk-directory"},
    }
    captured = capture_delete(monkeypatch)

    result = delete_ops.delete_items(None, tree_data, disks, {}, [selected])

    assert "конфликт типов" in result
    assert "disk-file" in result and "disk-directory" in result
    assert "удаление запрещено" in result
    assert captured == {}


@pytest.mark.parametrize(
    "selected",
    [
        ("photos", "X"),
        ("photos",),
    ],
    ids=["conflicting-object", "parent-directory"],
)
def test_move_items_rejects_file_directory_type_conflicts(monkeypatch, selected):
    conflict = ("photos", "X")
    common.TYPE_CONFLICTS[conflict] = {
        "files": {"disk-file"},
        "directories": {"disk-directory"},
    }
    tree_data = {"photos": {"X": {"inside.txt": None}}}
    disks = {
        ("photos",): {"disk-directory"},
        conflict: {"disk-file", "disk-directory"},
    }
    captured = configure_move(monkeypatch, "archive")

    result = move_ops.move_items(None, tree_data, disks, {}, [selected])

    assert "конфликт типов" in result
    assert "disk-file" in result and "disk-directory" in result
    assert "перемещение запрещено" in result
    assert captured == {}


def test_start_delete_rechecks_type_conflicts_before_launch():
    path = ("photos", "X")
    common.TYPE_CONFLICTS[path] = {
        "files": {"disk-file"},
        "directories": {"disk-directory"},
    }
    plan = [
        (path, "disk-directory", "/mnt/diskmap-tests/disk-directory/photos/X", True)
    ]

    result = delete_ops.start_delete(plan)

    assert "конфликт типов" in result
    assert "удаление запрещено" in result


def test_start_move_rechecks_type_conflicts_before_launch():
    path = ("photos", "X")
    common.TYPE_CONFLICTS[path] = {
        "files": {"disk-file"},
        "directories": {"disk-directory"},
    }
    plan = [
        (path, "disk-directory", "/mnt/diskmap-tests/disk-directory/photos/X", True)
    ]

    result = move_ops.start_move(
        plan, "/mnt/diskmap-tests/disk-target/archive", True, 0
    )

    assert "конфликт типов" in result
    assert "перемещение запрещено" in result


def test_build_tree_records_and_refreshes_file_directory_conflicts(tmp_path, monkeypatch):
    mount = str(tmp_path / "mnt")
    directory = f"{mount}/disk-directory/library/docs/X"
    hidden_file = f"{mount}/disk-file/library/docs/X"
    output = (
        f"d0 100.0 90.0\0{directory}\0"
        f"f12 200.0 95.0\0{hidden_file}\0"
    )

    monkeypatch.setattr(tree, "MOUNT", mount)
    monkeypatch.setattr(tree, "get_mounted_disks", lambda: ["disk-directory", "disk-file"])

    def fake_run(command, *_args, **_kwargs):
        if command.startswith("findmnt --json"):
            disk = "disk-directory" if "disk-directory" in command else "disk-file"
            return json.dumps({"filesystems": [{"target": f"{mount}/{disk}"}]})
        if command.startswith("findmnt --noheadings"):
            return "/dev/test\n"
        if command.startswith("set -e"):
            return output
        raise AssertionError(command)

    monkeypatch.setattr(tree, "run", fake_run)
    common.NOTES.clear()

    root, _disks, _sizes, _devices = tree.build_tree(["library"])

    path = ("library", "docs", "X")
    assert root["library"]["docs"]["X"] == {}
    assert tree.TYPE_CONFLICTS[path] == {
        "files": {"disk-file"},
        "directories": {"disk-directory"},
    }
    assert any("файл (disk-file) скрыт каталогом" in note for note in common.NOTES)

    def fake_run_without_file(command, *_args, **_kwargs):
        if command.startswith("findmnt --json"):
            disk = "disk-directory" if "disk-directory" in command else "disk-file"
            return json.dumps({"filesystems": [{"target": f"{mount}/{disk}"}]})
        if command.startswith("findmnt --noheadings"):
            return "/dev/test\n"
        if command.startswith("set -e"):
            return f"d0 100.0 90.0\0{directory}\0"
        raise AssertionError(command)

    monkeypatch.setattr(tree, "run", fake_run_without_file)
    tree.build_tree(["library"])
    assert tree.TYPE_CONFLICTS == {}


# ---------------------------------------------------------------------------
# File/directory type-conflict guards for copy, rename, and archive
# ---------------------------------------------------------------------------


def register_type_conflict(path=("photos", "album", "X")):
    common.TYPE_CONFLICTS[path] = {
        "files": {"disk-file"},
        "directories": {"disk-directory"},
    }


@pytest.mark.parametrize(
    "selected",
    [("photos", "album", "X"), ("photos", "album")],
    ids=["conflicting-object", "parent-directory"],
)
def test_copy_items_rejects_file_directory_type_conflicts(monkeypatch, selected):
    register_type_conflict()
    tree_data = {"photos": {"album": {"X": {"inside.txt": None}}}}

    def unexpected(*_args, **_kwargs):
        raise AssertionError("copy must stop before checking tools or prompting")

    monkeypatch.setattr(copy_ops.shutil, "which", unexpected)
    monkeypatch.setattr(copy_ops, "prompt_edit", unexpected)

    result = copy_ops.copy_items(None, tree_data, {}, {}, [selected])

    assert "конфликт типов" in result
    assert "копирование запрещено" in result
    assert "disk-file" in result and "disk-directory" in result


def test_start_copy_rechecks_type_conflicts_before_launch():
    register_type_conflict()
    path = ("photos", "album", "X")
    plan = [
        (path, "disk-directory",
         "/mnt/diskmap-tests/disk-directory/photos/album/X", True)
    ]

    result = copy_ops.start_copy(plan, "/tmp/diskmap-copy-conflict", 0)

    assert "конфликт типов" in result
    assert "копирование запрещено" in result


@pytest.mark.parametrize(
    "selected",
    [("photos", "album", "X"), ("photos", "album")],
    ids=["conflicting-object", "parent-directory"],
)
def test_bulk_rename_rejects_file_directory_type_conflicts(monkeypatch, selected):
    register_type_conflict()
    tree_data = {"photos": {"album": {"X": {"inside.txt": None}}}}

    def unexpected(*_args, **_kwargs):
        raise AssertionError("bulk rename must stop before opening the editor")

    monkeypatch.setattr(rename_ops, "edit_names", unexpected)

    message, state, changed = rename_ops.bulk_rename(
        None, tree_data, {}, {}, [selected]
    )

    assert "конфликт типов" in message
    assert "переименование запрещено" in message
    assert state == "fail"
    assert changed == []


@pytest.mark.parametrize(
    "selected",
    [("photos", "album", "X"), ("photos", "album")],
    ids=["conflicting-object", "parent-directory"],
)
def test_rename_one_rejects_file_directory_type_conflicts(selected):
    register_type_conflict()
    tree_data = {"photos": {"album": {"X": {"inside.txt": None}}}}

    message, state, changed = rename_ops.rename_one(
        tree_data, {}, {}, selected, "renamed"
    )

    assert "конфликт типов" in message
    assert "переименование запрещено" in message
    assert state == "fail"
    assert changed == []


def test_apply_renames_rechecks_type_conflicts_before_running_script(monkeypatch):
    register_type_conflict()
    path = ("photos", "album", "X")

    def unexpected(*_args, **_kwargs):
        raise AssertionError("rename script must not be executed")

    monkeypatch.setattr(rename_ops, "run", unexpected)

    message, state, changed = rename_ops.apply_renames(
        {"photos": {"album": {"X": {}}}},
        {path: {"disk-directory"}},
        {},
        [(path, "renamed")],
    )

    assert "конфликт типов" in message
    assert state == "fail"
    assert changed == []


@pytest.mark.parametrize(
    "selected",
    [("photos", "album", "X"), ("photos", "album")],
    ids=["conflicting-object", "parent-directory"],
)
def test_archive_items_rejects_file_directory_type_conflicts(monkeypatch, selected):
    register_type_conflict()
    tree_data = {"photos": {"album": {"X": {"inside.txt": None}}}}

    def unexpected(*_args, **_kwargs):
        raise AssertionError("archive must stop before prompting for destination")

    monkeypatch.setattr(files_ops, "prompt_edit", unexpected)

    result = files_ops.archive_items(
        None, tree_data, [(selected, "disk-directory")]
    )

    assert "конфликт типов" in result
    assert "архивирование запрещено" in result
