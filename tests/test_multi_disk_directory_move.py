"""Integration tests for merging same-named directories from multiple disks."""

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from diskmap_lib import operations
from diskmap_lib.ops import move as move_ops


def run_shell(script):
    return subprocess.run(
        ["sh", "-c", script],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=os.environ.copy(),
        check=False,
    )


def force_device_stats(monkeypatch, tmp_path, device_by_source, destination):
    """Give selected paths deterministic device IDs without mounting filesystems."""
    if not shutil.which("rsync"):
        pytest.skip("integration test requires rsync")

    real_stat = shutil.which("stat")
    assert real_stat

    bin_dir = tmp_path / "fake-device-bin"
    bin_dir.mkdir()
    lines = [
        "#!/bin/sh",
        'if [ "$1" = "-c" ] && [ "$2" = "%d" ]; then',
    ]
    for source, device in device_by_source.items():
        lines.append(
            f'  if [ "$4" = {shlex.quote(str(source))} ]; '
            f"then echo {device}; exit 0; fi"
        )
    lines.append(
        f'  if [ "$4" = {shlex.quote(str(destination))} ]; '
        "then echo 202; exit 0; fi"
    )
    lines.extend([
        "fi",
        f"exec {shlex.quote(real_stat)} \"$@\"",
    ])

    stat_stub = bin_dir / "stat"
    stat_stub.write_text("\n".join(lines) + "\n", encoding="utf-8")
    stat_stub.chmod(0o755)
    monkeypatch.setenv(
        "PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", "")
    )
    return bin_dir


def force_cross_device_stats(monkeypatch, tmp_path, sources, destination):
    """Make every source look like a different filesystem from the destination."""
    device_by_source = {
        str(source): 101 + index for index, source in enumerate(sources)
    }
    return force_device_stats(
        monkeypatch, tmp_path, device_by_source, destination
    )


@pytest.mark.parametrize("source_count", [2, 3])
def test_move_merges_same_named_directories_from_multiple_disks(
    tmp_path, monkeypatch, source_count
):
    """Unique files from same-named source directories must be combined."""
    sources = [
        tmp_path / f"disk-{index}" / "photos" / "album"
        for index in range(1, source_count + 1)
    ]
    destination = tmp_path / "disk-target" / "archive"

    for index, source in enumerate(sources, start=1):
        (source / "nested").mkdir(parents=True)
        (source / f"from-disk-{index}.txt").write_text(
            f"root file from disk {index}", encoding="utf-8"
        )
        (source / "nested" / f"nested-{index}.txt").write_text(
            f"nested file from disk {index}", encoding="utf-8"
        )

    force_cross_device_stats(monkeypatch, tmp_path, sources, destination)

    result = run_shell(
        operations.move_script(
            [str(source) for source in sources],
            [str(source) for source in sources],
            str(destination),
            create=True,
        )
    )

    merged = destination / "album"
    assert result.returncode == 0, result.stderr
    assert f"{operations.MOVE_FAST}0" in result.stdout
    assert f"{operations.MOVE_LEFT}0" in result.stdout
    assert result.stderr == ""

    for index, source in enumerate(sources, start=1):
        assert (merged / f"from-disk-{index}.txt").read_text(
            encoding="utf-8"
        ) == f"root file from disk {index}"
        assert (merged / "nested" / f"nested-{index}.txt").read_text(
            encoding="utf-8"
        ) == f"nested file from disk {index}"
        assert not source.exists()


def test_move_keeps_second_source_file_when_names_collide_across_disks(
    tmp_path, monkeypatch
):
    """A same-name collision must not overwrite data or delete the losing source."""
    source_a = tmp_path / "disk-a" / "photos" / "album"
    source_b = tmp_path / "disk-b" / "photos" / "album"
    destination = tmp_path / "disk-c" / "archive"
    source_a.mkdir(parents=True)
    source_b.mkdir(parents=True)

    (source_a / "shared.txt").write_text("version from disk A", encoding="utf-8")
    (source_b / "shared.txt").write_text("version from disk B", encoding="utf-8")
    (source_b / "only-b.txt").write_text("unique to disk B", encoding="utf-8")

    sources = [source_a, source_b]
    force_cross_device_stats(monkeypatch, tmp_path, sources, destination)

    result = run_shell(
        operations.move_script(
            [str(source) for source in sources],
            [str(source) for source in sources],
            str(destination),
            create=True,
        )
    )

    merged = destination / "album"
    assert result.returncode == 0, result.stderr
    assert (merged / "shared.txt").read_text(encoding="utf-8") == "version from disk A"
    assert (merged / "only-b.txt").read_text(encoding="utf-8") == "unique to disk B"
    assert not source_a.exists()
    assert (source_b / "shared.txt").read_text(encoding="utf-8") == "version from disk B"
    assert not (source_b / "only-b.txt").exists()
    assert source_b.is_dir()
    assert f"{operations.MOVE_LEFT}1" in result.stdout
    assert result.stderr == ""


def test_move_merges_into_existing_destination_directory_without_overwrite(
    tmp_path, monkeypatch
):
    """Existing target files are preserved while new files are merged."""
    source_a = tmp_path / "disk-a" / "photos" / "album"
    source_b = tmp_path / "disk-b" / "photos" / "album"
    destination = tmp_path / "disk-c" / "archive"
    source_a.mkdir(parents=True)
    source_b.mkdir(parents=True)
    target = destination / "album"
    target.mkdir(parents=True)

    (target / "keep.txt").write_text("already on destination", encoding="utf-8")
    (source_a / "keep.txt").write_text("from disk A", encoding="utf-8")
    (source_b / "keep.txt").write_text("from disk B", encoding="utf-8")
    (source_a / "new-a.txt").write_text("new A", encoding="utf-8")
    (source_b / "new-b.txt").write_text("new B", encoding="utf-8")

    sources = [source_a, source_b]
    force_cross_device_stats(monkeypatch, tmp_path, sources, destination)

    result = run_shell(
        operations.move_script(
            [str(source) for source in sources],
            [str(source) for source in sources],
            str(destination),
            create=False,
        )
    )

    assert result.returncode == 0, result.stderr
    assert (target / "keep.txt").read_text(encoding="utf-8") == "already on destination"
    assert (target / "new-a.txt").read_text(encoding="utf-8") == "new A"
    assert (target / "new-b.txt").read_text(encoding="utf-8") == "new B"
    assert (source_a / "keep.txt").read_text(encoding="utf-8") == "from disk A"
    assert (source_b / "keep.txt").read_text(encoding="utf-8") == "from disk B"
    assert f"{operations.MOVE_LEFT}2" in result.stdout
    assert result.stderr == ""


def test_move_items_builds_plan_for_same_named_directory_on_two_disks(monkeypatch):
    """The UI planner must pass both physical copies of one logical directory."""
    path = ("photos", "album")
    tree = {"photos": {"album": {"cover.jpg": None}}}
    disks = {path: {"disk-a", "disk-b"}}
    captured = {}

    monkeypatch.setattr(
        move_ops, "prompt_edit",
        lambda *args, **kwargs: "../../disk-c/archive",
    )

    def preflight(destination, names):
        captured["preflight"] = (destination, names)
        return {"rsync": True, "dir": True, "free": None, "exists": []}

    def start(plan, destination, create, total):
        captured["started"] = (plan, destination, create, total)
        return "started"

    monkeypatch.setattr(move_ops, "move_preflight", preflight)
    monkeypatch.setattr(move_ops, "confirm_lines", lambda *args: True)
    monkeypatch.setattr(move_ops, "start_move", start)

    result = move_ops.move_items(None, tree, disks, {path: 4096}, [path])

    destination = "/mnt/diskmap-tests/disk-c/archive"
    assert result == "started"
    assert captured["preflight"] == (destination, ["album", "album"])
    plan, actual_destination, create, total = captured["started"]
    assert plan == [
        (path, "disk-a", "/mnt/diskmap-tests/disk-a/photos/album", True),
        (path, "disk-b", "/mnt/diskmap-tests/disk-b/photos/album", True),
    ]
    assert actual_destination == destination
    assert create is False
    assert total == 0


@pytest.mark.parametrize(
    ("order", "same_device_index", "cross_device_index"),
    [
        ((0, 1), 0, 1),
        ((1, 0), 1, 0),
    ],
    ids=["same-filesystem-first", "cross-filesystem-first"],
)
def test_move_merges_same_named_directories_across_fast_and_rsync_paths(
    tmp_path, monkeypatch, order, same_device_index, cross_device_index
):
    """A same-filesystem directory is moved first; the other source is merged by rsync."""
    source_same = tmp_path / "disk-same" / "photos" / "album"
    source_cross = tmp_path / "disk-cross" / "photos" / "album"
    destination = tmp_path / "disk-target" / "archive"

    source_same.mkdir(parents=True)
    source_cross.mkdir(parents=True)
    (source_same / "shared.txt").write_text("same filesystem wins", encoding="utf-8")
    (source_same / "only-same.txt").write_text("same-only", encoding="utf-8")
    (source_cross / "shared.txt").write_text("cross filesystem loses", encoding="utf-8")
    (source_cross / "only-cross.txt").write_text("cross-only", encoding="utf-8")

    physical_sources = [source_same, source_cross]
    sources = [physical_sources[index] for index in order]
    force_device_stats(
        monkeypatch,
        tmp_path,
        {str(source_same): 202, str(source_cross): 303},
        destination,
    )

    result = run_shell(
        operations.move_script(
            [str(source) for source in sources],
            [str(source) for source in sources],
            str(destination),
            create=True,
        )
    )

    merged = destination / "album"
    assert result.returncode == 0, result.stderr
    assert (merged / "shared.txt").read_text(encoding="utf-8") == "same filesystem wins"
    assert (merged / "only-same.txt").read_text(encoding="utf-8") == "same-only"
    assert (merged / "only-cross.txt").read_text(encoding="utf-8") == "cross-only"

    assert not source_same.exists()
    assert (source_cross / "shared.txt").read_text(encoding="utf-8") == "cross filesystem loses"
    assert not (source_cross / "only-cross.txt").exists()
    assert source_cross.is_dir()

    assert f"{operations.MOVE_FAST_ITEM}{same_device_index}" in result.stdout
    assert f"{operations.MOVE_RSYNC_SOURCE}{cross_device_index}" in result.stdout
    assert f"{operations.MOVE_FAST}1" in result.stdout
    assert f"{operations.MOVE_LEFT}1" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize(
    "order",
    [(0, 1, 2), (2, 1, 0)],
    ids=["forward-source-order", "reverse-source-order"],
)
def test_move_preserves_later_collisions_across_three_disks(
    tmp_path, monkeypatch, order
):
    """The first source wins each name collision; later copies remain at their sources."""
    physical_sources = [
        tmp_path / f"disk-{index}" / "photos" / "album"
        for index in range(1, 4)
    ]
    destination = tmp_path / "disk-target" / "archive"

    for index, source in enumerate(physical_sources, start=1):
        source.mkdir(parents=True)
        (source / "shared.txt").write_text(
            f"version from disk {index}", encoding="utf-8"
        )
        (source / f"only-{index}.txt").write_text(
            f"unique to disk {index}", encoding="utf-8"
        )

    sources = [physical_sources[index] for index in order]
    force_cross_device_stats(monkeypatch, tmp_path, sources, destination)

    result = run_shell(
        operations.move_script(
            [str(source) for source in sources],
            [str(source) for source in sources],
            str(destination),
            create=True,
        )
    )

    merged = destination / "album"
    winner = order[0] + 1
    assert result.returncode == 0, result.stderr
    assert (merged / "shared.txt").read_text(encoding="utf-8") == f"version from disk {winner}"
    for index in range(1, 4):
        assert (merged / f"only-{index}.txt").read_text(
            encoding="utf-8"
        ) == f"unique to disk {index}"

    for index, source in enumerate(physical_sources, start=1):
        if index == winner:
            assert not source.exists()
        else:
            assert (source / "shared.txt").read_text(
                encoding="utf-8"
            ) == f"version from disk {index}"
            assert not (source / f"only-{index}.txt").exists()
            assert source.is_dir()

    assert f"{operations.MOVE_LEFT}2" in result.stdout
    assert result.stderr == ""


@pytest.mark.parametrize(
    "file_first",
    [True, False],
    ids=["file-source-first", "directory-source-first"],
)
def test_move_keeps_file_directory_name_conflicts_without_data_loss(
    tmp_path, monkeypatch, file_first
):
    """When file and directory names collide, rsync keeps the directory and leaves the file."""
    file_source = tmp_path / "disk-file" / "photos" / "album"
    directory_source = tmp_path / "disk-directory" / "photos" / "album"
    destination = tmp_path / "disk-target" / "archive"

    file_source.mkdir(parents=True)
    (file_source / "item").write_text("the conflicting file", encoding="utf-8")
    (directory_source / "item").mkdir(parents=True)
    (directory_source / "item" / "nested.txt").write_text(
        "the directory contents", encoding="utf-8"
    )

    sources = (
        [file_source, directory_source]
        if file_first
        else [directory_source, file_source]
    )
    force_cross_device_stats(monkeypatch, tmp_path, sources, destination)

    result = run_shell(
        operations.move_script(
            [str(source) for source in sources],
            [str(source) for source in sources],
            str(destination),
            create=True,
        )
    )

    merged_item = destination / "album" / "item"
    assert result.returncode == 0, result.stderr
    assert merged_item.is_dir()
    assert (merged_item / "nested.txt").read_text(
        encoding="utf-8"
    ) == "the directory contents"
    assert (file_source / "item").read_text(
        encoding="utf-8"
    ) == "the conflicting file"
    assert not directory_source.exists()
    assert f"{operations.MOVE_LEFT}1" in result.stdout
    assert result.stderr == ""


def test_move_keeps_unprocessed_sources_after_partial_rsync_failure(
    tmp_path, monkeypatch
):
    """A failed rsync may have moved earlier files, but untouched sources must survive."""
    source_a = tmp_path / "disk-a" / "photos" / "album"
    source_b = tmp_path / "disk-b" / "photos" / "album"
    destination = tmp_path / "disk-target" / "archive"
    source_a.mkdir(parents=True)
    source_b.mkdir(parents=True)
    (source_a / "only-a.txt").write_text("transferred before failure", encoding="utf-8")
    (source_b / "only-b.txt").write_text("not transferred", encoding="utf-8")

    bin_dir = force_cross_device_stats(
        monkeypatch, tmp_path, [source_a, source_b], destination
    )
    real_rsync = shutil.which("rsync")
    assert real_rsync
    rsync_wrapper = bin_dir / "rsync"
    rsync_wrapper.write_text(
        f"#!{sys.executable}\n"
        "import subprocess\n"
        "import sys\n"
        f"real_rsync = {real_rsync!r}\n"
        "args = sys.argv[1:]\n"
        "try:\n"
        "    separator = args.index('--')\n"
        "    source_args = args[separator + 1:]\n"
        "    if len(source_args) < 2:\n"
        "        raise ValueError\n"
        "except (ValueError, IndexError):\n"
        "    sys.exit(97)\n"
        "command = [real_rsync, *args[:separator], '--', source_args[0], source_args[-1]]\n"
        "result = subprocess.run(command, check=False)\n"
        "if result.returncode:\n"
        "    sys.exit(result.returncode)\n"
        "sys.exit(23)\n",
        encoding="utf-8",
    )
    rsync_wrapper.chmod(0o755)

    result = run_shell(
        operations.move_script(
            [str(source_a), str(source_b)],
            [str(source_a), str(source_b)],
            str(destination),
            create=True,
        )
    )

    merged = destination / "album"
    assert result.returncode == 23
    assert (merged / "only-a.txt").read_text(
        encoding="utf-8"
    ) == "transferred before failure"
    assert not (merged / "only-b.txt").exists()
    assert source_a.is_dir()
    assert not (source_a / "only-a.txt").exists()
    assert (source_b / "only-b.txt").read_text(
        encoding="utf-8"
    ) == "not transferred"
    assert operations.MOVE_LEFT not in result.stdout
