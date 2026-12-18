"""Background-task guards, delete validations, rename rules, editor quoting."""

import shlex
from pathlib import Path

import pytest

from diskmap_lib import common, operation_log
from diskmap_lib.ops import delete as delete_ops
from diskmap_lib.ops import files as file_ops
from diskmap_lib.ops import rename as rename_ops


def running_job(kind="archive"):
    common.JOBS.append({"state": "run", "kind": kind})


def test_delete_items_blocked_while_background_task_runs(monkeypatch):
    running_job()
    started = []
    monkeypatch.setattr(delete_ops, "start_delete", lambda plan: started.append(plan))
    path = ("docs", "a.txt")

    result = delete_ops.delete_items(
        None, {"docs": {"a.txt": None}}, {path: {"disk1"}}, {}, [path]
    )

    assert "удаление недоступно" in result
    assert started == []


def test_start_delete_blocked_while_background_task_runs():
    running_job()
    plan = [(("docs", "a.txt"), "disk1", "/mnt/diskmap-tests/disk1/docs/a.txt", False)]
    assert "удаление недоступно" in delete_ops.start_delete(plan)


@pytest.mark.parametrize(
    ("plan", "fragment"),
    [
        ([ (("disk1",), "disk1", "/mnt/diskmap-tests/disk1", True) ],
         "верхнюю папку диска удалять нельзя"),
        ([ (("docs", "a.txt"), "disk1", "/mnt/diskmap-tests/disk1/docs/OTHER.txt", False) ],
         "путь не соответствует выбранному объекту"),
        ([ (("docs", "a.txt"), "disk1", "/etc/passwd", False) ],
         "путь удаления вне диска"),
    ],
)
def test_start_delete_refuses_unsafe_plans(plan, fragment):
    assert fragment in delete_ops.start_delete(plan)


def test_start_delete_launch_failure_is_logged(tmp_path, monkeypatch):
    monkeypatch.setattr(delete_ops, "SSH_HOST", "")

    def boom(*a, **k):
        raise OSError("нет sh")

    monkeypatch.setattr(delete_ops.subprocess, "Popen", boom)
    monkeypatch.setattr(delete_ops, "verify_sources_mounted", lambda _sources, **_kw: "")
    plan = [(("docs", "a.txt"), "disk1", "/mnt/diskmap-tests/disk1/docs/a.txt", False)]

    note = delete_ops.start_delete(plan)

    assert note.startswith("не удалось запустить удаление")
    # LOG_FILE belongs to the operation_log module, not diskmap_lib.common.
    log = Path(operation_log.LOG_FILE).read_text(encoding="utf-8")
    assert "not-started" in log


def test_archive_items_blocked_while_background_task_runs():
    running_job()
    result = file_ops.archive_items(None, {}, [(("docs", "a.txt"), "disk1")])
    assert "создание архива недоступно" in result


def test_archive_items_prompt_cancel(monkeypatch):
    monkeypatch.setattr(file_ops, "extracting_now", lambda: False)
    monkeypatch.setattr(file_ops, "prompt_edit", lambda *a, **k: None)
    tree = {"docs": {"a.txt": None}}
    result = file_ops.archive_items(None, tree, [(("docs", "a.txt"), "disk1")])
    assert result == "создание архива отменено"


def test_archive_items_relative_destination_joined_to_base(monkeypatch):
    monkeypatch.setattr(file_ops, "extracting_now", lambda: False)
    monkeypatch.setattr(file_ops, "prompt_edit", lambda *a, **k: "backup.tar.gz")
    captured = {}
    monkeypatch.setattr(
        file_ops, "create_archive",
        lambda sources, dest: captured.update(dest=dest) or "started",
    )
    tree = {"docs": {"a.txt": None}}

    file_ops.archive_items(None, tree, [(("docs", "a.txt"), "disk1")])

    assert captured["dest"] == "/mnt/diskmap-tests/disk1/docs/backup.tar.gz"


@pytest.mark.parametrize(
    ("new", "old", "fragment"),
    [
        ("", "a.txt", "пустым"),
        ("a.txt", "a.txt", "не изменилось"),
        ("sub/a.txt", "a.txt", "не должно быть «/»"),
        ("..", "a.txt", "недопустимое имя"),
        ("bad\tname", "a.txt", "невидимые символы"),
    ],
)
def test_name_error_rules(new, old, fragment):
    assert fragment in rename_ops.name_error(new, old)


def test_bulk_pairs_marks_swap_targets_allowed():
    a = ("folder", "a.txt")
    b = ("folder", "b.txt")
    disks = {a: {"disk1"}, b: {"disk1"}}
    pairs, labels = rename_ops.bulk_pairs([(a, "b.txt"), (b, "a.txt")], disks)
    assert [allow for _, _, _, allow in pairs] == ["1", "1"]
    assert len(labels) == 2


def test_bulk_pairs_plain_rename_not_allowed_to_clobber():
    a = ("folder", "a.txt")
    pairs, _ = rename_ops.bulk_pairs([(a, "c.txt")], {a: {"disk1"}})
    assert pairs[0][3] == "0"


def test_edit_text_files_remote_command_is_shell_quoted(monkeypatch):
    monkeypatch.setattr(file_ops, "SSH_HOST", "host")
    monkeypatch.delenv("DISKMAP_REMOTE_EDITOR", raising=False)
    captured = {}

    def fake_terminal(stdscr, argv, cwd=None):
        captured["argv"] = argv
        return 0, ""

    monkeypatch.setattr(file_ops, "run_in_terminal", fake_terminal)
    hostile = "/mnt/disk1/docs/$(touch pwned); 'x'.txt"

    file_ops.edit_text_files(None, [(hostile, "x.txt", "disk1")])

    argv = captured["argv"]
    assert argv[0] == "ssh" and "-tt" in argv
    remote_cmd = argv[-1]
    assert remote_cmd.startswith("exec ")
    assert shlex.split(remote_cmd)[1:] == ["nvim", hostile]
