"""Regression tests for archive safety with duplicate paths across disks."""

from diskmap_lib import app as app_ops


def test_archive_multidisk_guard_allows_single_disk_file():
    path = ("media", "clip.mp4")

    assert app_ops.archive_multidisk_conflict([path], {path: {"disk1"}}) is None


def test_archive_multidisk_guard_allows_single_disk_directory():
    path = ("photos",)

    assert app_ops.archive_multidisk_conflict([path], {path: {"disk1"}}) is None


def test_archive_multidisk_guard_blocks_file_on_multiple_disks():
    path = ("media", "clip.mp4")

    assert app_ops.archive_multidisk_conflict(
        [path], {path: {"disk1", "disk2"}}
    ) == path


def test_archive_multidisk_guard_blocks_directory_on_multiple_disks():
    path = ("photos",)

    assert app_ops.archive_multidisk_conflict(
        [path], {path: {"disk1", "disk2"}}
    ) == path


def test_archive_multidisk_guard_checks_all_visual_selection_paths():
    first = ("media", "one.mp4")
    second = ("photos", "show")

    assert app_ops.archive_multidisk_conflict(
        [first, second],
        {first: {"disk1"}, second: {"disk1", "disk2"}},
    ) == second


def test_archive_multidisk_guard_returns_none_for_empty_selection():
    assert app_ops.archive_multidisk_conflict([], {}) is None
