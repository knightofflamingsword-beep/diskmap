"""ZIP filename decoding tests for Windows/Russian legacy archives."""

import zipfile
import zlib


def _write_zip(path, entries, encoding=None, utf8_flag=False, monkeypatch=None):
    """Write entries with controlled filename bytes/UTF-8 flag."""
    if encoding is None:
        with zipfile.ZipFile(path, "w") as zf:
            for name, data in entries:
                zf.writestr(name, data)
        return

    def encode_filename(info):
        flags = info.flag_bits | (0x800 if utf8_flag else 0)
        return info.filename.encode(encoding), flags

    monkeypatch.setattr(zipfile.ZipInfo, "_encodeFilenameFlags", encode_filename)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in entries:
            zf.writestr(name, data)


def _extract(dm, archive, destination):
    return dm.safe_extract_zip(str(archive), str(destination))


def test_zip_decodes_cp866_filename_and_nested_russian_directories(
    dm, tmp_path, monkeypatch
):
    archive = tmp_path / "cp866.zip"
    destination = tmp_path / "out"
    _write_zip(
        archive,
        [("Документы/Отчёт.txt", "данные".encode("utf-8"))],
        encoding="cp866",
        monkeypatch=monkeypatch,
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "Документы" / "Отчёт.txt").read_bytes() == "данные".encode("utf-8")


def test_zip_decodes_utf8_without_utf8_flag(dm, tmp_path, monkeypatch):
    archive = tmp_path / "utf8-no-flag.zip"
    destination = tmp_path / "out"
    _write_zip(
        archive, [("Отчёт.txt", b"ok")], encoding="utf-8", monkeypatch=monkeypatch
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "Отчёт.txt").read_bytes() == b"ok"


def test_zip_keeps_utf8_flagged_names_unchanged(dm, tmp_path):
    archive = tmp_path / "utf8-flag.zip"
    destination = tmp_path / "out"
    _write_zip(archive, [("Отчёт.txt", b"ok")])

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "Отчёт.txt").read_bytes() == b"ok"



def test_utf8_flag_takes_priority_over_explicit_encoding(dm, tmp_path, monkeypatch):
    archive = tmp_path / "utf8-priority.zip"
    destination = tmp_path / "out"
    monkeypatch.setenv("DISKMAP_ZIP_ENCODING", "cp866")
    _write_zip(archive, [("Отчёт.txt", b"ok")])

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "Отчёт.txt").read_bytes() == b"ok"

def test_zip_keeps_ascii_names(dm, tmp_path, monkeypatch):
    archive = tmp_path / "ascii.zip"
    destination = tmp_path / "out"
    _write_zip(
        archive, [("folder/readme.txt", b"ok")], encoding="cp437", monkeypatch=monkeypatch
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "folder" / "readme.txt").read_bytes() == b"ok"


def test_zip_uses_explicit_encoding_for_legacy_names(dm, tmp_path, monkeypatch):
    archive = tmp_path / "cp1251.zip"
    destination = tmp_path / "out"
    monkeypatch.setenv("DISKMAP_ZIP_ENCODING", "cp1251")
    _write_zip(
        archive, [("Привет.txt", b"ok")], encoding="cp1251", monkeypatch=monkeypatch
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "Привет.txt").read_bytes() == b"ok"


def test_zip_unknown_explicit_encoding_warns_and_uses_default(
    dm, tmp_path, monkeypatch
):
    archive = tmp_path / "unknown-encoding.zip"
    destination = tmp_path / "out"
    monkeypatch.setenv("DISKMAP_ZIP_ENCODING", "not-a-real-codec")
    _write_zip(
        archive, [("Отчёт.txt", b"ok")], encoding="cp866", monkeypatch=monkeypatch
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "Отчёт.txt").read_bytes() == b"ok"
    assert any("неизвестная кодировка DISKMAP_ZIP_ENCODING" in n for n in dm.NOTES)


def test_zip_checks_traversal_after_legacy_name_decoding(
    dm, tmp_path, monkeypatch
):
    archive = tmp_path / "traversal-cp866.zip"
    destination = tmp_path / "out"
    _write_zip(
        archive,
        [("../escape.txt", b"outside"), ("Безопасно.txt", b"inside")],
        encoding="cp866",
        monkeypatch=monkeypatch,
    )

    assert _extract(dm, archive, destination) == (1, 1, [], False)
    assert not (tmp_path / "escape.txt").exists()
    assert (destination / "Безопасно.txt").read_bytes() == b"inside"


def test_zip_does_not_change_orig_filename(dm, tmp_path, monkeypatch):
    archive = tmp_path / "orig-name.zip"
    destination = tmp_path / "out"
    original_open = zipfile.ZipFile.open
    observed = []

    def checked_open(zf, info, mode="r", *args, **kwargs):
        if mode == "r":
            observed.append((info.filename, info.orig_filename))
        return original_open(zf, info, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", checked_open)
    _write_zip(
        archive, [("Отчёт.txt", b"ok")], encoding="cp866", monkeypatch=monkeypatch
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert observed
    assert observed[0][0] == "Отчёт.txt"
    assert observed[0][1] != "Отчёт.txt"
    assert (destination / "Отчёт.txt").read_bytes() == b"ok"

def _write_unicode_path_zip(path, entries, monkeypatch):
    """Write legacy filename bytes with a valid Info-ZIP Unicode Path field."""
    raw_names = {name: raw for name, raw, _data in entries}
    extras = {}
    for name, raw_name, _data in entries:
        payload = (
            b"\x01"
            + zlib.crc32(raw_name).to_bytes(4, "little")
            + name.encode("utf-8")
        )
        extras[name] = (
            (0x7075).to_bytes(2, "little")
            + len(payload).to_bytes(2, "little")
            + payload
        )

    def encode_filename(info):
        return raw_names[info.filename], info.flag_bits & ~0x800

    monkeypatch.setattr(zipfile.ZipInfo, "_encodeFilenameFlags", encode_filename)
    with zipfile.ZipFile(path, "w") as zf:
        for name, _raw_name, data in entries:
            info = zipfile.ZipInfo(name)
            info.extra = extras[name]
            zf.writestr(info, data)


def test_zip_uses_unicode_path_extra_for_russian_filename(dm, tmp_path, monkeypatch):
    archive = tmp_path / "unicode-path-russian.zip"
    destination = tmp_path / "out"
    _write_unicode_path_zip(
        archive,
        [("Отчёт.txt", "Отчёт.txt".encode("cp866"), b"ok")],
        monkeypatch,
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "Отчёт.txt").read_bytes() == b"ok"


def test_zip_uses_unicode_path_extra_for_cp437_cafe_filename(dm, tmp_path, monkeypatch):
    archive = tmp_path / "unicode-path-cafe.zip"
    destination = tmp_path / "out"
    _write_unicode_path_zip(
        archive,
        [("café.txt", "café.txt".encode("cp437"), b"ok")],
        monkeypatch,
    )

    assert _extract(dm, archive, destination) == (1, 0, [], False)
    assert (destination / "café.txt").read_bytes() == b"ok"
