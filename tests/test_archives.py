"""Tests for safe ZIP extraction using isolated temporary directories."""
import os
import stat
import zipfile


def test_safe_zip_extracts_nested_files(dm, tmp_path):
    archive = tmp_path / "valid.zip"
    destination = tmp_path / "out"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("photos/", "")
        zf.writestr("photos/one.jpg", b"image-data")
        zf.writestr("notes/readme.txt", "hello")

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(
        str(archive), str(destination)
    )

    assert extracted == 2
    assert skipped == 0
    assert errors == []
    assert cancelled is False
    assert (destination / "photos" / "one.jpg").read_bytes() == b"image-data"
    assert (destination / "notes" / "readme.txt").read_text() == "hello"


def test_safe_zip_rejects_traversal_absolute_and_windows_paths(dm, tmp_path):
    archive = tmp_path / "hostile.zip"
    destination = tmp_path / "out"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.txt", "outside")
        zf.writestr("/absolute.txt", "outside")
        zf.writestr("C:/drive.txt", "outside")
        zf.writestr(r"folder\\windows.txt", "outside")
        zf.writestr("safe.txt", "inside")

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(
        str(archive), str(destination)
    )

    assert extracted == 1
    assert skipped == 4
    assert errors == []
    assert cancelled is False
    assert (destination / "safe.txt").read_text() == "inside"
    assert not (tmp_path / "escape.txt").exists()
    assert not (destination / "absolute.txt").exists()
    assert not (destination / "C:" / "drive.txt").exists()


def test_safe_zip_does_not_overwrite_existing_files(dm, tmp_path):
    archive = tmp_path / "collision.zip"
    destination = tmp_path / "out"
    destination.mkdir()
    (destination / "same.txt").write_text("original")
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("same.txt", "replacement")

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(
        str(archive), str(destination)
    )

    assert extracted == 0
    assert skipped == 1
    assert errors == []
    assert cancelled is False
    assert (destination / "same.txt").read_text() == "original"


def test_safe_zip_skips_symlink_entries(dm, tmp_path):
    archive = tmp_path / "symlink.zip"
    destination = tmp_path / "out"
    info = zipfile.ZipInfo("link")
    info.create_system = 3
    info.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(info, "target.txt")

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(
        str(archive), str(destination)
    )

    assert extracted == 0
    assert skipped == 1
    assert errors == []
    assert cancelled is False
    assert not (destination / "link").exists()


def test_safe_zip_refuses_to_follow_symlink_parent(dm, tmp_path):
    archive = tmp_path / "parent-link.zip"
    destination = tmp_path / "out"
    outside = tmp_path / "outside"
    destination.mkdir()
    outside.mkdir()
    (destination / "redirect").symlink_to(outside, target_is_directory=True)
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("redirect/escaped.txt", "must-not-escape")

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(
        str(archive), str(destination)
    )

    assert extracted == 0
    assert skipped == 1
    assert errors
    assert cancelled is False
    assert not (outside / "escaped.txt").exists()


def test_safe_zip_honors_cancellation_before_extracting(dm, tmp_path):
    archive = tmp_path / "cancel.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("file.txt", "data")

    result = dm.safe_extract_zip(
        str(archive), str(tmp_path / "out"), cancelled=lambda: True
    )

    assert result == (0, 0, [], True)



def test_safe_zip_file_permissions_respect_umask(dm, tmp_path):
    archive = tmp_path / "permissions.zip"
    destination = tmp_path / "out"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("readable.txt", "payload")

    old_umask = os.umask(0o027)
    try:
        result = dm.safe_extract_zip(str(archive), str(destination))
    finally:
        os.umask(old_umask)

    extracted_path = destination / "readable.txt"
    assert result == (1, 0, [], False)
    assert stat.S_IMODE(extracted_path.stat().st_mode) == 0o640