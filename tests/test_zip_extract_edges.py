"""safe_extract_zip edge cases beyond the basic traversal tests."""

import stat
import zipfile

import pytest

from diskmap_lib import archives


def make_zip(path, entries):
    with zipfile.ZipFile(path, "w") as zf:
        for name, data, attr in entries:
            if attr is None:
                zf.writestr(name, data)
            else:
                info = zipfile.ZipInfo(name)
                info.create_system = 3
                info.external_attr = attr << 16
                zf.writestr(info, data)


def test_dangling_symlink_target_is_skipped_and_preserved(dm, tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "link").symlink_to(str(tmp_path / "nowhere"))
    archive = tmp_path / "a.zip"
    make_zip(archive, [("link", "replace?", None)])

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(str(archive), str(dest))

    assert (extracted, skipped, cancelled) == (0, 1, False)
    assert (dest / "link").is_symlink()
    assert not (dest / "link").exists()


def test_file_blocking_directory_component_is_skipped(dm, tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "blocker").write_text("i am a file")
    archive = tmp_path / "a.zip"
    make_zip(archive, [("blocker/child.txt", "through?", None)])

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(str(archive), str(dest))

    assert extracted == 0 and skipped == 1 and errors
    assert (dest / "blocker").read_text() == "i am a file"
    assert not (dest / "blocker" / "child.txt").exists()


def test_duplicate_entries_first_wins(dm, tmp_path):
    dest = tmp_path / "out"
    archive = tmp_path / "a.zip"
    with pytest.warns(UserWarning, match="Duplicate name"):
        make_zip(archive, [("dup.txt", "first", None), ("dup.txt", "second", None)])

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(str(archive), str(dest))

    assert extracted == 1 and skipped == 1
    assert (dest / "dup.txt").read_text() == "first"


def test_special_file_and_dot_components_are_skipped(dm, tmp_path):
    dest = tmp_path / "out"
    archive = tmp_path / "a.zip"
    make_zip(archive, [
        ("fifo", "", stat.S_IFIFO | 0o600),
        ("a/../b.txt", "escape?", None),
        ("a/./c.txt", "dot?", None),
        ("ok.txt", "inside", None),
    ])

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(str(archive), str(dest))

    assert extracted == 1 and skipped == 3
    assert (dest / "ok.txt").read_text() == "inside"
    assert not (tmp_path / "b.txt").exists()


def test_directory_entry_via_external_attr(dm, tmp_path):
    dest = tmp_path / "out"
    archive = tmp_path / "a.zip"
    make_zip(archive, [("attrdir", "", stat.S_IFDIR | 0o755)])

    dm.safe_extract_zip(str(archive), str(dest))

    assert (dest / "attrdir").is_dir()


def test_cancel_mid_file_removes_partial_keeps_finished(dm, tmp_path):
    dest = tmp_path / "out"
    dest.mkdir()
    archive = tmp_path / "a.zip"
    make_zip(archive, [
        ("done.txt", "finished", None),
        ("partial.bin", b"x" * (3 * 1024 * 1024), None),
    ])

    result = dm.safe_extract_zip(
        str(archive), str(dest), cancelled=lambda: (dest / "partial.bin").exists()
    )

    assert result == (1, 0, [], True)
    assert (dest / "done.txt").read_text() == "finished"
    assert not (dest / "partial.bin").exists()

def test_corrupt_zip_member_is_reported_and_partial_file_removed(dm, tmp_path):
    archive = tmp_path / "corrupt-member.zip"
    destination = tmp_path / "out"
    payload = b"UNIQUE-CONTENT-TO-CORRUPT"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as zf:
        zf.writestr("broken.txt", payload)

    raw = archive.read_bytes()
    offset = raw.index(payload)
    damaged = bytearray(raw)
    damaged[offset] ^= 0x01
    archive.write_bytes(damaged)

    extracted, skipped, errors, cancelled = dm.safe_extract_zip(
        str(archive), str(destination)
    )

    assert extracted == 0
    assert skipped == 0
    assert errors and "broken.txt" in errors[0]
    assert cancelled is False
    assert not (destination / "broken.txt").exists()
