"""Tests for navigation, paths, tree rendering helpers, and formatting."""
import time

import pytest


@pytest.mark.parametrize(
    ("key", "cur", "expected"),
    [
        ("j", 2, 3),
        ("KEY_DOWN", 2, 3),
        ("k", 2, 1),
        ("KEY_UP", 2, 1),
        ("KEY_NPAGE", 2, 5),
        ("KEY_PPAGE", 5, 2),
        ("g", 7, 0),
        ("G", 2, 9),
    ],
)
def test_navigate_keys(dm, key, cur, expected):
    assert dm.navigate(key, cur, 10, 3) == expected


def test_navigate_clamps_at_boundaries(dm):
    assert dm.navigate("j", 9, 10, 3) == 9
    assert dm.navigate("k", 0, 10, 3) == 0
    assert dm.navigate("KEY_NPAGE", 8, 10, 4) == 9
    assert dm.navigate("KEY_PPAGE", 1, 10, 4) == 0
    assert dm.navigate("x", 2, 10, 3) is None


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("movie.MKV", "mkv"),
        ("archive.tar.gz", "gz"),
        (".hidden", ""),
        ("no-extension", ""),
    ],
)
def test_ext_is_case_insensitive(dm, name, expected):
    assert dm.ext(name) == expected


def test_paths_and_disk_selection(dm):
    assert dm.first_disk({("photos", "a.jpg"): {"disk2", "disk1"}}, ("photos", "a.jpg")) == "disk1"
    assert dm.first_disk({}, ("missing",)) is None
    assert dm.full_path(("photos", "a.jpg"), "disk1") == (
        "/mnt/diskmap-tests/disk1/photos/a.jpg"
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (0, "0B"),
        (512, "512B"),
        (1024, "1.0KiB"),
        (1024**2, "1.0MiB"),
        (1024**3, "1.0GiB"),
    ],
)
def test_human_size_format(dm, value, expected):
    assert dm.human(value) == expected


def test_time_formatting(dm):
    assert dm.fmt_time(0) == "0:00"
    assert dm.fmt_time(65) == "1:05"
    assert dm.fmt_time(3600) == "1:00:00"
    assert dm.fmt_time(-5) == "0:00"


def test_clean_replaces_control_characters(dm):
    assert dm.clean("диск\nфайл\tA") == "диск·файл·A"
    assert dm.clean("обычный текст") == "обычный текст"


def test_to_ts_handles_invalid_and_negative_values(dm):
    assert dm.to_ts("12.5") == 12.5
    assert dm.to_ts("-4") == 0.0
    assert dm.to_ts("not-a-time") == 0.0


def test_sort_keeps_directories_before_files(dm):
    dm.SORT.update(mode="name", rev=False)
    tree = {
        "z-file.txt": None,
        "b-folder": {"inside.txt": None},
        "A-file.txt": None,
    }
    assert [name for name, _ in dm.sort_items(tree)] == [
        "b-folder", "A-file.txt", "z-file.txt"
    ]


def test_all_paths_and_flatten_respect_expanded_directories(dm):
    dm.SORT.update(mode="name", rev=False)
    tree = {"folder": {"inside.txt": None}, "loose.txt": None}

    assert list(dm.all_paths(tree)) == [
        ("folder",), ("folder", "inside.txt"), ("loose.txt",)
    ]

    rows = dm.flatten(tree, expanded={("folder",)})
    assert [row[0] for row in rows] == [
        ("folder",), ("folder", "inside.txt"), ("loose.txt",)
    ]

    collapsed = dm.flatten(tree, expanded=set())
    assert [row[0] for row in collapsed] == [("folder",), ("loose.txt",)]


def test_filter_keeps_only_match_and_its_ancestors(dm):
    matches = [("folder", "keep.txt")]
    predicate, ancestors = dm.make_filter(matches)

    assert ancestors == {("folder",)}
    assert predicate(("folder",))
    assert predicate(("folder", "keep.txt"))
    assert not predicate(("folder", "other.txt"))
    assert not predicate(("elsewhere",))

    rows = dm.flatten(
        {"folder": {"keep.txt": None, "other.txt": None}, "elsewhere": {}},
        expanded={("folder",)},
        ok=predicate,
    )
    assert [row[0] for row in rows] == [("folder",), ("folder", "keep.txt")]


def test_next_match_wraps_in_both_directions(dm):
    matches = [("a",), ("b",), ("c",)]
    positions = {path: index for index, path in enumerate(matches)}

    assert dm.next_match(matches, positions, ("b",), 1) == ("c",)
    assert dm.next_match(matches, positions, ("c",), 1) == ("a",)
    assert dm.next_match(matches, positions, ("b",), -1) == ("a",)
    assert dm.next_match(matches, positions, ("a",), -1) == ("c",)
    assert dm.next_match([], {}, ("a",), 1) is None


def test_format_date_uses_selected_timestamp(dm):
    dm.TIMES[("file.txt",)] = (1_700_000_000, 1_600_000_000)
    dm.SORT.update(mode="mtime", rev=False)
    assert dm.fmt_date(("file.txt",)) == time.strftime(
        "%Y-%m-%d", time.localtime(1_700_000_000)
    )

    dm.SORT.update(mode="btime", rev=False)
    assert dm.fmt_date(("file.txt",)) == time.strftime(
        "%Y-%m-%d", time.localtime(1_600_000_000)
    )
    assert dm.fmt_date(("missing",)) == "—"
