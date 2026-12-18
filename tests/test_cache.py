"""Cache key freshness for local and remote files."""

import os

from diskmap_lib import common


def test_cache_name_changes_when_file_size_changes(tmp_path):
    path = tmp_path / "preview.mkv"
    path.write_bytes(b"one")
    first = common.cache_name(str(path), path.name)

    path.write_bytes(b"a different payload")
    second = common.cache_name(str(path), path.name)

    assert first != second


def test_cache_name_changes_when_mtime_changes_without_size_change(tmp_path):
    path = tmp_path / "preview.mkv"
    path.write_bytes(b"same-size")
    first = common.cache_name(str(path), path.name)

    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    second = common.cache_name(str(path), path.name)

    assert first != second


def test_cache_name_uses_remote_size_and_mtime(monkeypatch):
    monkeypatch.setattr(common, "SSH_HOST", "test-host")
    metadata = iter([
        "42 2026-12-17 02:00:00.000000001 +0000",
        "42 2026-12-17 02:00:01.000000001 +0000",
    ])
    commands = []

    def fake_run(command):
        commands.append(command)
        return next(metadata)

    monkeypatch.setattr(common, "run", fake_run)
    first = common.cache_name("/mnt/disk/movie #1.mkv", "movie.mkv")
    second = common.cache_name("/mnt/disk/movie #1.mkv", "movie.mkv")

    assert first != second
    assert len(commands) == 2
    assert "movie #1.mkv" in commands[0]


def test_cache_name_normalizes_timestamp_representations():
    remote = "/mnt/disk/preview.mkv"
    size = 42

    from_find_seconds = common.cache_name(
        remote, "preview.mkv", size=size, mtime=1700000000.125
    )
    from_stat_ns = common.cache_name(
        remote, "preview.mkv", size=size, mtime=1700000000125000000
    )
    from_remote_stat = common.cache_name(
        remote,
        "preview.mkv",
        size=size,
        mtime="2023-11-14 22:13:20.125000000 +0000",
    )

    assert from_find_seconds == from_stat_ns == from_remote_stat
