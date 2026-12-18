"""Safety guards: quit confirmation, rename locks, destination-disk and extract checks."""

import os
import subprocess

import pytest

from diskmap_lib import app as app_ops
from diskmap_lib import archives, common, tree
from diskmap_lib.ops import move as move_ops


def running(kind, name="job"):
    common.JOBS.append({"state": "run", "kind": kind, "name": name})


def test_quit_warning_empty_when_idle():
    assert app_ops.quit_warning(common.JOBS) == []


def test_quit_warning_ignores_finished_jobs():
    common.JOBS.append({"state": "done", "kind": "move", "name": "old"})
    assert app_ops.quit_warning(common.JOBS) == []


def test_quit_warning_lists_running_jobs():
    running("move", "photos")
    running("delete", "cleanup")
    common.JOBS.append({"state": "done", "kind": "copy", "name": "finished"})

    warning = app_ops.quit_warning(common.JOBS)

    assert warning
    assert "photos" in warning[0] and "cleanup" in warning[0]
    assert "finished" not in warning[0]


def test_confirm_quit_skips_confirmation_when_idle(monkeypatch):
    def unexpected(*args, **kwargs):
        raise AssertionError("idle quit must not show a confirmation")

    monkeypatch.setattr(app_ops, "confirm_lines", unexpected)

    assert app_ops.confirm_quit(None, common.JOBS) is True


def test_confirm_quit_uses_confirmation_for_running_jobs(monkeypatch):
    running("move", "photos")
    captured = {}

    def confirm(_stdscr, lines, question):
        captured["lines"] = lines
        captured["question"] = question
        return False

    monkeypatch.setattr(app_ops, "confirm_lines", confirm)

    assert app_ops.confirm_quit(None, common.JOBS) is False
    assert "photos" in captured["lines"][0]
    assert "Выйти" in captured["question"]


def test_rename_allowed_when_idle():
    assert app_ops.rename_block_reason() is None


@pytest.mark.parametrize(
    ("kind", "fragment"),
    [
        ("move", "перемещение"),
        ("copy", "копирование"),
        ("delete", "удаление"),
    ],
)
def test_rename_blocked_during_operations(kind, fragment):
    running(kind)

    reason = app_ops.rename_block_reason()

    assert reason and fragment in reason


def configure_move(monkeypatch, entered):
    captured = {}
    monkeypatch.setattr(move_ops, "prompt_edit", lambda *a, **k: entered)
    monkeypatch.setattr(
        move_ops,
        "move_preflight",
        lambda dest, names: {
            "rsync": True, "dir": True, "free": None, "exists": []
        },
    )
    monkeypatch.setattr(move_ops, "confirm_lines", lambda *a, **k: True)

    def start(plan, dest, create, total):
        captured["started"] = (plan, dest, create, total)
        return "started"

    monkeypatch.setattr(move_ops, "start_move", start)
    return captured


def test_move_rejects_unknown_destination_disk(monkeypatch):
    path = ("media", "clip.mp4")
    tree = {"media": {"clip.mp4": None}}
    captured = configure_move(monkeypatch, "../../disk9/inbox")

    result = move_ops.move_items(
        None, tree, {path: {"disk1"}}, {path: 100}, [path],
        known_disks={"disk1", "disk2"},
    )

    assert "не распознан" in result and "disk9" in result
    assert "started" not in captured


def test_move_accepts_known_destination_disk(monkeypatch):
    path = ("media", "clip.mp4")
    tree = {"media": {"clip.mp4": None}}
    captured = configure_move(monkeypatch, "../../disk2/inbox")

    result = move_ops.move_items(
        None, tree, {path: {"disk1"}}, {path: 100}, [path],
        known_disks={"disk1", "disk2"},
    )

    assert result == "started"
    assert captured["started"][1] == "/mnt/diskmap-tests/disk2/inbox"


def test_move_without_known_disks_keeps_legacy_behavior(monkeypatch):
    path = ("media", "clip.mp4")
    tree = {"media": {"clip.mp4": None}}
    captured = configure_move(monkeypatch, "../../disk9/inbox")

    result = move_ops.move_items(
        None, tree, {path: {"disk1"}}, {path: 100}, [path]
    )

    assert result == "started"
    assert captured["started"][1] == "/mnt/diskmap-tests/disk9/inbox"


def test_extract_rejects_control_characters_in_destination(tmp_path):
    dest = str(tmp_path / "bad\nname")

    message = archives.extract("/remote/a.tar", "a.tar", "tar", dest, 0)

    assert "управляющие символы" in message
    assert not common.JOBS


def test_app_confirms_quit_from_main_menu_while_jobs_run(monkeypatch):
    class Screen:
        def keypad(self, _enabled):
            pass

    menu_results = iter(((None, 0), (None, 0)))
    decisions = iter((False, True))
    confirmations = []

    monkeypatch.setattr(app_ops.curses, "curs_set", lambda *_args: None)
    monkeypatch.setattr(app_ops, "init_colors", lambda *_args: None)
    monkeypatch.setattr(app_ops, "cache_dir", lambda: "/tmp")
    monkeypatch.setattr(app_ops, "prune_cache", lambda *_args: None)
    monkeypatch.setattr(app_ops, "load_state", lambda: {})
    monkeypatch.setattr(app_ops, "menu", lambda *_args: next(menu_results))

    def confirm(_stdscr, lines, question):
        confirmations.append((lines, question))
        return next(decisions)

    monkeypatch.setattr(app_ops, "confirm_lines", confirm)
    running("move", "photos")

    app_ops.app(Screen(), ["films"])

    assert len(confirmations) == 2
    assert "photos" in confirmations[0][0][0]
    assert "Выйти" in confirmations[0][1]


def test_get_mounted_disks_scans_mount_root_and_checks_mountpoint(
    tmp_path, monkeypatch
):
    mount_root = tmp_path / "mnt"
    (mount_root / "disk-source").mkdir(parents=True)
    (mount_root / "disk-not-mounted").mkdir()
    (mount_root / "ordinary-file").write_text("not a disk", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "mountpoint.log"
    command = bin_dir / "mountpoint"
    command.write_text(
        '#!/bin/sh\n'
        '[ "$1" = "-q" ] || exit 2\n'
        'shift\n'
        '[ "$1" = "--" ] && shift\n'
        'printf "%s\\n" "$1" >> "$MOUNTPOINT_LOG"\n'
        'case "$1" in "$TEST_MOUNT_ROOT/disk-source") exit 0 ;; esac\n'
        'exit 1\n',
        encoding="utf-8",
    )
    command.chmod(0o755)
    monkeypatch.setattr(tree, "MOUNT", str(mount_root))
    monkeypatch.setenv("TEST_MOUNT_ROOT", str(mount_root))
    monkeypatch.setenv("MOUNTPOINT_LOG", str(log))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    assert tree.get_mounted_disks() == ["disk-source"]
    checked = log.read_text(encoding="utf-8").splitlines()
    assert set(checked) == {
        str(mount_root / "disk-source"),
        str(mount_root / "disk-not-mounted"),
    }


def test_move_accepts_disk_discovered_by_mountpoint_scan(
    tmp_path, monkeypatch
):
    mount_root = tmp_path / "mnt"
    (mount_root / "disk-source").mkdir(parents=True)
    (mount_root / "disk-not-mounted").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command = bin_dir / "mountpoint"
    command.write_text(
        '#!/bin/sh\n'
        '[ "$1" = "-q" ] || exit 2\n'
        'shift\n'
        '[ "$1" = "--" ] && shift\n'
        'case "$1" in "$TEST_MOUNT_ROOT/disk-source") exit 0 ;; esac\n'
        'exit 1\n',
        encoding="utf-8",
    )
    command.chmod(0o755)
    monkeypatch.setattr(tree, "MOUNT", str(mount_root))
    monkeypatch.setattr(move_ops, "MOUNT", str(mount_root))
    monkeypatch.setenv("TEST_MOUNT_ROOT", str(mount_root))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    mounted_disks = tree.get_mounted_disks()
    assert mounted_disks == ["disk-source"]

    path = ("media", "clip.mp4")
    captured = configure_move(monkeypatch, "../../disk-source/inbox")
    result = move_ops.move_items(
        None, {"media": {"clip.mp4": None}},
        {path: {"disk-source"}}, {path: 100}, [path],
        known_disks=mounted_disks,
    )

    assert result == "started"
    assert captured["started"][1] == str(mount_root / "disk-source" / "inbox")


def test_move_script_refuses_unmounted_target_before_mkdir(tmp_path, monkeypatch):
    mount_root = tmp_path / "mnt"
    mount_root.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command = bin_dir / "mountpoint"
    command.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    command.chmod(0o755)
    monkeypatch.setattr(move_ops, "MOUNT", str(mount_root))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    dest = str(mount_root / "disk-unmounted" / "new-folder")
    script = move_ops.move_script([], [], dest, create=True)
    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 98
    assert "destination disk is not mounted" in result.stderr
    assert not (mount_root / "disk-unmounted").exists()


def test_get_mounted_disks_last_unmounted_directory_does_not_set_failure_status(
    tmp_path, monkeypatch
):
    mount_root = tmp_path / "mnt"
    (mount_root / "disk-unmounted").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    command = bin_dir / "mountpoint"
    command.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    command.chmod(0o755)
    monkeypatch.setattr(tree, "MOUNT", str(mount_root))
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    common.NOTES.clear()

    assert tree.get_mounted_disks() == []
    assert common.NOTES == []


def test_stop_action_stops_player_without_cancelling_background_jobs(monkeypatch):
    running("move", "photos")
    monkeypatch.setattr(app_ops, "stop_playback", lambda: 1)

    def unexpected(*_args, **_kwargs):
        raise AssertionError("background jobs must not be cancelled with playback")

    monkeypatch.setattr(app_ops, "cancel_jobs", unexpected)
    monkeypatch.setattr(app_ops, "confirm_lines", unexpected)

    message = app_ops.stop_action(None)

    assert "плеер остановлен" in message
    assert "x ещё раз" in message
    assert common.JOBS[0]["state"] == "run"


def test_stop_action_requires_confirmation_before_cancelling_jobs(monkeypatch):
    running("move", "photos")
    monkeypatch.setattr(app_ops, "stop_playback", lambda: 0)
    captured = {}

    def confirm(_stdscr, lines, question):
        captured["lines"] = lines
        captured["question"] = question
        return False

    def unexpected():
        raise AssertionError("cancel_jobs must not run after a declined confirmation")

    monkeypatch.setattr(app_ops, "confirm_lines", confirm)
    monkeypatch.setattr(app_ops, "cancel_jobs", unexpected)

    message = app_ops.stop_action(None)

    assert message == "остановка фоновых задач отменена"
    assert "photos" in captured["lines"][0]
    assert "удалена" in captured["lines"][1]
    assert "y — остановить" in captured["question"]
    assert common.JOBS[0]["state"] == "run"


def test_stop_action_cancels_jobs_after_confirmation(monkeypatch):
    running("delete", "cleanup")
    monkeypatch.setattr(app_ops, "stop_playback", lambda: 0)
    monkeypatch.setattr(app_ops, "confirm_lines", lambda *_args: True)
    calls = []
    monkeypatch.setattr(app_ops, "cancel_jobs", lambda: calls.append("cancel") or 1)

    message = app_ops.stop_action(None)

    assert message == "■ останавливаю фоновые задачи…"
    assert calls == ["cancel"]



def test_stop_action_does_not_offer_second_press_when_no_jobs_run(monkeypatch):
    monkeypatch.setattr(app_ops, "stop_playback", lambda: 1)

    message = app_ops.stop_action(None)

    assert message == "■ плеер остановлен"
