"""Tests for move planning, validation, preflight and background execution."""

import io
import os
from types import SimpleNamespace

import pytest

from diskmap_lib import common
from diskmap_lib.ops import move as move_ops
from diskmap_lib.ops import transfer


def configure_move_dialogs(
    monkeypatch, *, entered="archive", info=None, confirmed=True
):
    """Replace interactive UI and capture the move flow at its boundaries."""
    captured = {}
    preflight_info = info or {
        "rsync": True,
        "dir": True,
        "free": None,
        "exists": [],
    }

    def prompt(_stdscr, label, default, completion_base=None):
        captured["prompt"] = (label, default, completion_base)
        return entered

    def preflight(dest, names):
        captured["preflight"] = (dest, names)
        return dict(preflight_info)

    def confirm(_stdscr, lines, prompt_text):
        captured["confirmation"] = (lines, prompt_text)
        return confirmed

    def start(plan, dest, create, total):
        captured["started"] = (plan, dest, create, total)
        return "started"

    monkeypatch.setattr(move_ops, "prompt_edit", prompt)
    monkeypatch.setattr(move_ops, "move_preflight", preflight)
    monkeypatch.setattr(move_ops, "confirm_lines", confirm)
    monkeypatch.setattr(move_ops, "start_move", start)
    return captured


def test_move_items_collapses_nested_selection_and_builds_one_plan(monkeypatch):
    folder = ("photos", "album")
    image = ("photos", "album", "one.jpg")
    subalbum = ("photos", "album", "subalbum")
    tree = {"photos": {"album": {"one.jpg": None, "subalbum": {"two.jpg": None}}}}
    disks = {folder: {"disk1"}, image: {"disk1"}, subalbum: {"disk1"}}
    sizes = {folder: 4096, image: 1024, subalbum: 3072}
    captured = configure_move_dialogs(monkeypatch)

    result = move_ops.move_items(None, tree, disks, sizes, [folder, image, subalbum])

    expected_source = "/mnt/diskmap-tests/disk1/photos/album"
    expected_dest = "/mnt/diskmap-tests/disk1/photos/archive"
    assert result == "started"
    assert captured["prompt"][1:] == (
        "/mnt/diskmap-tests/disk1/photos/",
        "/mnt/diskmap-tests/disk1/photos",
    )
    assert captured["preflight"] == (expected_dest, ["album"])
    plan, dest, create, total = captured["started"]
    assert plan == [(folder, "disk1", expected_source, True)]
    assert dest == expected_dest
    assert create is False
    # Same-filesystem mv is estimated separately from the rsync progress total.
    assert total == 0


def test_move_items_includes_all_disk_copies_for_one_selected_path(monkeypatch):
    path = ("media", "clip.mp4")
    tree = {"media": {"clip.mp4": None}}
    disks = {path: {"disk1", "disk2"}}
    sizes = {path: 8192}
    captured = configure_move_dialogs(
        monkeypatch,
        entered="../../disk3/inbox",
        info={
            "rsync": True,
            "dir": False,
            "free": 1,
            "exists": [],
        },
    )

    result = move_ops.move_items(None, tree, disks, sizes, [path])

    expected_dest = "/mnt/diskmap-tests/disk3/inbox"
    assert result == "started"
    assert captured["preflight"] == (expected_dest, ["clip.mp4", "clip.mp4"])
    plan, dest, create, total = captured["started"]
    assert plan == [
        (path, "disk1", "/mnt/diskmap-tests/disk1/media/clip.mp4", False),
        (path, "disk2", "/mnt/diskmap-tests/disk2/media/clip.mp4", False),
    ]
    assert dest == expected_dest
    assert create is True
    # A merged multi-disk source has no reliable single progress total.
    assert total == 0
    lines, _ = captured["confirmation"]
    joined = "\n".join(lines)
    assert "со всех дисков" in joined
    assert "места может не хватить" in joined


def test_move_items_rejects_top_level_disk_directory(monkeypatch):
    captured = configure_move_dialogs(monkeypatch)
    result = move_ops.move_items(
        None, {"disk1": {"file.txt": None}},
        {("disk1",): {"disk1"}}, {}, [("disk1",)],
    )

    assert result == "верхнюю папку перемещать нельзя"
    assert "prompt" not in captured
    assert "preflight" not in captured


def test_move_items_rejects_destination_inside_source_directory(monkeypatch):
    folder = ("photos", "album")
    tree = {"photos": {"album": {"nested": {"image.jpg": None}}}}
    disks = {folder: {"disk1"}}
    captured = configure_move_dialogs(monkeypatch, entered="album/nested")

    result = move_ops.move_items(None, tree, disks, {}, [folder])

    assert "нельзя переместить папку в саму себя" in result
    assert "preflight" not in captured


@pytest.mark.parametrize(
    ("entered", "expected"),
    [
        ("/tmp/outside", "назначение должно быть внутри"),
        ("bad\nfolder", "табы или переводы строк"),
    ],
)
def test_move_items_rejects_unsafe_destination(monkeypatch, entered, expected):
    path = ("docs", "readme.txt")
    tree = {"docs": {"readme.txt": None}}
    disks = {path: {"disk1"}}
    captured = configure_move_dialogs(monkeypatch, entered=entered)

    result = move_ops.move_items(None, tree, disks, {}, [path])

    assert expected in result
    assert "preflight" not in captured


def test_move_items_rejects_duplicate_names_from_different_directories(monkeypatch):
    first = ("docs", "report.txt")
    second = ("archive", "report.txt")
    tree = {
        "docs": {"report.txt": None},
        "archive": {"report.txt": None},
    }
    disks = {first: {"disk1"}, second: {"disk1"}}
    captured = configure_move_dialogs(monkeypatch)

    result = move_ops.move_items(None, tree, disks, {}, [first, second])

    assert "одинаковые имена в разных папках" in result
    assert "preflight" not in captured


def test_move_items_skips_sources_already_in_destination(monkeypatch):
    path = ("photos", "one.jpg")
    tree = {"photos": {"one.jpg": None}}
    disks = {path: {"disk1"}}
    captured = configure_move_dialogs(monkeypatch, entered=".")

    result = move_ops.move_items(None, tree, disks, {}, [path])

    assert result == "всё уже лежит в этой папке"
    assert "preflight" not in captured
    assert "started" not in captured


def test_move_items_rejects_move_when_size_exceeds_available_space(monkeypatch):
    path = ("media", "large.bin")
    tree = {"media": {"large.bin": None}}
    disks = {path: {"disk1"}}
    sizes = {path: 10_000}
    captured = configure_move_dialogs(
        monkeypatch,
        entered="../../disk2/target",
        info={
            "rsync": True,
            "dir": True,
            "free": 1024,
            "exists": [],
        },
    )

    result = move_ops.move_items(None, tree, disks, sizes, [path])

    assert "не хватает места" in result
    assert "preflight" in captured
    assert "confirmation" not in captured
    assert "started" not in captured


def test_move_items_requires_a_disk_for_each_selected_source(monkeypatch):
    path = ("docs", "readme.txt")
    captured = configure_move_dialogs(monkeypatch)

    result = move_ops.move_items(
        None, {"docs": {"readme.txt": None}}, {path: set()}, {}, [path]
    )

    assert "не найден диск" in result
    assert "prompt" not in captured


def test_move_preflight_parses_server_capabilities_and_existing_names(monkeypatch):
    scripts = []

    def fake_run(script):
        scripts.append(script)
        return "MOUNTED\nPATHOK\nNORSYNC\nDIR\nFREE 1234\nEXISTS 0\nEXISTS invalid\n"

    monkeypatch.setattr(move_ops, "run", fake_run)

    info = move_ops.move_preflight(
        "/mnt/diskmap-tests/disk1/destination", ["a file's.txt", "other.txt"]
    )

    assert info == {
        "rsync": False,
        "dir": True,
        "free": 1234 * 1024,
        "exists": [0],
        "path_ok": True,
    }
    assert len(scripts) == 1
    assert "mountpoint -q -- /mnt/diskmap-tests/disk1" in scripts[0]
    assert "'\"'\"'" in scripts[0]


def test_move_preflight_rejects_unmounted_destination_disk(monkeypatch):
    monkeypatch.setattr(move_ops, "run", lambda _script: "NOTMOUNTED\n")

    with pytest.raises(RuntimeError, match="диск назначения.*не смонтирован"):
        move_ops.move_preflight(
            "/mnt/diskmap-tests/disk-offline/destination", ["file.txt"]
        )


def test_move_preflight_propagates_transport_failure(monkeypatch):
    def fail(_script):
        raise RuntimeError("ssh unavailable")

    monkeypatch.setattr(move_ops, "run", fail)

    with pytest.raises(RuntimeError, match="ssh unavailable"):
        move_ops.move_preflight("/mnt/diskmap-tests/disk1/dest", ["file.txt"])


def test_start_move_refuses_to_run_during_delete_or_with_unsafe_rsync_options(
    monkeypatch,
):
    plan = [(("docs", "file.txt"), "disk1",
             "/mnt/diskmap-tests/disk1/docs/file.txt", False)]

    common.JOBS.append({"state": "run", "kind": "delete"})
    assert "идёт удаление" in move_ops.start_move(plan, "/mnt/diskmap-tests/disk1/out", False, 0)
    common.JOBS.clear()

    monkeypatch.setattr(transfer, "RSYNC_OPTS", ["-rlt", "--delete"])
    assert "опасные опции rsync" in move_ops.start_move(
        plan, "/mnt/diskmap-tests/disk1/out", False, 0
    )


def test_start_move_parses_background_progress_and_reports_success(monkeypatch):
    plan = [(("photos", "one.jpg"), "disk1",
             "/mnt/diskmap-tests/disk1/photos/one.jpg", False)]
    output = (
        b"__diskmap_fast__1\n"
        b"__diskmap_left__0\n"
        b"one.jpg\n"
        b"100B 100% 1MB/s 0:00:00\n"
    )
    read_fd, write_fd = os.pipe()
    os.write(write_fd, output)
    os.close(write_fd)
    process = SimpleNamespace(stdout=os.fdopen(read_fd, "rb"), wait=lambda: 0)
    popen_calls = []

    def fake_popen(argv, **kwargs):
        popen_calls.append((argv, kwargs))
        return process

    class InlineThread:
        def __init__(self, target, daemon):
            self.target = target
            self.daemon = daemon

        def start(self):
            self.target()

    monkeypatch.setattr(move_ops.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(move_ops, "temp_log", lambda _prefix: (io.StringIO(), None))
    monkeypatch.setattr(move_ops, "append_move_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(move_ops.threading, "Thread", InlineThread)
    monkeypatch.setattr(move_ops, "verify_sources_mounted", lambda _sources: "")

    result = move_ops.start_move(
        plan, "/mnt/diskmap-tests/disk1/destination", False, 100
    )

    assert result == ""
    assert len(popen_calls) == 1
    argv, kwargs = popen_calls[0]
    assert argv[:2] == ["sh", "-c"]
    assert "--remove-source-files" in argv[2]
    assert "--ignore-existing" in argv[2]
    assert kwargs["start_new_session"] is True

    job = next(job for job in common.JOBS if job.get("kind") == "move")
    assert job["state"] == "done"
    assert job["fast"] == 1
    assert job["done"] == 100
    assert any("✔ перемещено" in note and "мгновенно: 1" in note
               for note in common.AUTO_RESCAN)
