"""Regression coverage for command handling, archives, cache and path completion."""

import os
import stat
import subprocess
from types import SimpleNamespace

import pytest

from diskmap_lib import archives, common, dialogs


# ---------------------------------------------------------------------------
# Command execution and user-facing notes
# ---------------------------------------------------------------------------


def test_take_notes_deduplicates_limits_and_clears_queue(dm):
    dm.NOTES.extend(["first", "second", "first", "third", "fourth"])

    message = dm.take_notes()

    assert message == "⚠ first; second; third; …ещё 1"
    assert dm.NOTES == []
    assert dm.take_notes() == ""


def test_take_notes_preserves_success_prefix(dm):
    dm.NOTES.append("✔ archive extracted")

    assert dm.take_notes() == "✔ archive extracted"


def test_run_local_command_returns_stdout_and_records_failure(monkeypatch):
    monkeypatch.setattr(common, "SSH_HOST", "")
    monkeypatch.setattr(
        common.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=b"partial output", stderr=b"permission denied\nmore detail",
            returncode=2,
        ),
    )

    assert common.run("example") == "partial output"
    assert common.NOTES == ["permission denied"]


def test_run_ssh_requires_remote_exit_marker(monkeypatch):
    monkeypatch.setattr(common, "SSH_HOST", "test-host")
    monkeypatch.setattr(
        common.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=b"", stderr=b"connection closed", returncode=255,
        ),
    )

    with pytest.raises(RuntimeError, match="connection closed"):
        common.run("true")


def test_run_ssh_uses_remote_exit_code_and_keeps_warning(monkeypatch):
    monkeypatch.setattr(common, "SSH_HOST", "test-host")
    stderr = b"remote warning\n" + common.EXIT_MARK.encode() + b"7\n"
    monkeypatch.setattr(
        common.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=b"remote output", stderr=stderr, returncode=0,
        ),
    )

    assert common.run("false") == "remote output"
    assert common.NOTES == ["remote warning"]


def test_run_converts_timeout_to_runtime_error(monkeypatch):
    monkeypatch.setattr(common, "SSH_HOST", "")
    monkeypatch.setattr(
        common.subprocess, "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired("sh", 2)
        ),
    )

    with pytest.raises(RuntimeError, match="не завершилась за 2 с"):
        common.run("sleep 10", timeout=2)


def test_start_reports_missing_executable(monkeypatch):
    def missing(*args, **kwargs):
        raise FileNotFoundError(2, "not found", "missing-player")

    monkeypatch.setattr(common.subprocess, "Popen", missing)

    process, error = common.start(["missing-player"])

    assert process is None
    assert "missing-player" in error


# ---------------------------------------------------------------------------
# Archive type detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        ("7-zip archive data", "7z"),
        ("RAR archive data", "rar"),
        ("Zip archive data", "zip"),
        ("Java archive data (JAR)", "zip"),
        ("POSIX tar archive", "tar"),
    ],
)
def test_archive_kind_detects_plain_archive_signatures(monkeypatch, description, expected):
    calls = []
    monkeypatch.setattr(
        archives, "run",
        lambda command, **kwargs: calls.append(command) or description,
    )

    assert archives.archive_kind("/remote/archive.bin") == expected
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("outer", "inner", "expected"),
    [
        ("gzip compressed data", "POSIX tar archive", "gzip"),
        ("XZ compressed data", "POSIX tar archive", "xz"),
        ("bzip2 compressed data", "POSIX tar archive", "bzip2"),
        ("Zstandard compressed data", "POSIX tar archive", "zstd"),
        ("zstd compressed data", "POSIX tar archive", "zstd"),
        ("gzip compressed data", "ASCII text", None),
    ],
)
def test_archive_kind_inspects_compressed_content(monkeypatch, outer, inner, expected):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return outer if len(calls) == 1 else inner

    monkeypatch.setattr(archives, "run", fake_run)

    assert archives.archive_kind("/remote/archive.tar.gz") == expected
    assert len(calls) == (2 if expected or inner == "ASCII text" else 1)


def test_archive_kind_returns_none_for_unknown_file_without_deep_probe(monkeypatch):
    calls = []
    monkeypatch.setattr(
        archives, "run",
        lambda command, **kwargs: calls.append(command) or "ASCII text",
    )

    assert archives.archive_kind("/remote/readme.txt") is None
    assert len(calls) == 1


# ---------------------------------------------------------------------------
# Cache safety and pruning
# ---------------------------------------------------------------------------


def test_cache_dir_creates_private_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = common.cache_dir()

    assert os.path.isdir(path)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o700


def test_cache_dir_rejects_symlink(tmp_path, monkeypatch):
    target = tmp_path / "target"
    target.mkdir()
    cache = tmp_path / "diskmap"
    cache.symlink_to(target, target_is_directory=True)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))

    with pytest.raises(RuntimeError, match="небезопасен"):
        common.cache_dir()


def test_cache_dir_repairs_overly_permissive_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    path = tmp_path / "diskmap"
    path.mkdir(mode=0o777)
    path.chmod(0o777)

    assert common.cache_dir() == str(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_prune_cache_removes_expired_files_and_old_partial_logs(tmp_path, monkeypatch):
    now = 2_000_000_000
    monkeypatch.setattr(common.time, "time", lambda: now)
    old_regular = tmp_path / "old-media.bin"
    fresh_regular = tmp_path / "fresh-media.bin"
    old_partial = tmp_path / ".part-stale"
    fresh_log = tmp_path / "log-fresh"
    for path in (old_regular, fresh_regular, old_partial, fresh_log):
        path.write_bytes(b"x")
    os.utime(old_regular, (now - 1000, now - 1000))
    os.utime(fresh_regular, (now - 10, now - 10))
    os.utime(old_partial, (now - 90000, now - 90000))
    os.utime(fresh_log, (now - 10, now - 10))

    common.prune_cache(str(tmp_path), limit=1024, age=100)

    assert not old_regular.exists()
    assert not old_partial.exists()
    assert fresh_regular.exists()
    assert fresh_log.exists()


# ---------------------------------------------------------------------------
# Destination path completion
# ---------------------------------------------------------------------------


def test_path_completion_filters_hidden_and_nonmatching_names(monkeypatch):
    monkeypatch.setattr(dialogs, "MOUNT", "/mnt/diskmap-tests")
    monkeypatch.setattr(
        dialogs, "run",
        lambda command, timeout=5: "alpha\0alpine\0.hidden\0beta\0",
    )

    matches, start, end, typed = dialogs.complete_path_component(
        "photos/al", len("photos/al"), "/mnt/diskmap-tests"
    )

    assert matches == ["alpha", "alpine"]
    assert (start, end, typed) == (7, 9, "al")


def test_path_completion_allows_hidden_names_when_prefix_starts_with_dot(monkeypatch):
    monkeypatch.setattr(dialogs, "MOUNT", "/mnt/diskmap-tests")
    monkeypatch.setattr(dialogs, "run", lambda *args, **kwargs: ".cache\0.config\0visible\0")

    matches, *_ = dialogs.complete_path_component(
        "photos/.", len("photos/."), "/mnt/diskmap-tests"
    )

    assert matches == [".cache", ".config"]


def test_path_completion_refuses_paths_outside_mount_without_running_find(monkeypatch):
    monkeypatch.setattr(dialogs, "MOUNT", "/mnt/diskmap-tests")

    def unexpected(*args, **kwargs):
        raise AssertionError("find must not run outside the allowed mount")

    monkeypatch.setattr(dialogs, "run", unexpected)

    matches, start, end, typed = dialogs.complete_path_component(
        "/etc/pa", len("/etc/pa"), "/"
    )

    assert matches == []
    assert (start, end, typed) == (5, 7, "pa")


def test_completion_lines_wrap_and_report_hidden_entries():
    lines = dialogs.completion_lines(
        ["alpha", "beta", "gamma", "delta", "epsilon"], width=18, height=2
    )

    assert len(lines) == 2
    assert lines[0] == "alpha/  beta/"
    assert lines[1].startswith("… ещё ")
    assert "каталогов" in lines[1]


def test_completion_lines_handles_empty_and_zero_height():
    assert dialogs.completion_lines([], width=20, height=3) == []
    assert dialogs.completion_lines(["one"], width=20, height=0) == []

def test_run_ssh_rejects_malformed_remote_exit_marker(monkeypatch):
    monkeypatch.setattr(common, "SSH_HOST", "test-host")
    stderr = b"remote output\n" + common.EXIT_MARK.encode() + b"not-an-exit-code\n"
    monkeypatch.setattr(
        common.subprocess, "run",
        lambda *args, **kwargs: SimpleNamespace(
            stdout=b"partial output", stderr=stderr, returncode=0,
        ),
    )

    with pytest.raises(RuntimeError, match="некорректный код завершения"):
        common.run("true")


def test_run_ssh_converts_transport_timeout_to_runtime_error(monkeypatch):
    monkeypatch.setattr(common, "SSH_HOST", "test-host")
    monkeypatch.setattr(
        common.subprocess, "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            subprocess.TimeoutExpired("ssh", 3)
        ),
    )

    with pytest.raises(RuntimeError, match="не завершилась за 3 с"):
        common.run("sleep 30", timeout=3)
