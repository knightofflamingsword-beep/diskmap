"""Archive creation: failure/cancel cleanup, validations, layout, extractors."""

import os
import signal
import subprocess
import tarfile
import time

import pytest

from diskmap_lib import archives


def test_script_missing_member_publishes_nothing_and_cleans_temp(tmp_path):
    root = tmp_path / "src"
    root.mkdir()
    (root / "a.txt").write_text("A")
    dest = tmp_path / "bundle.tar.gz"
    script = archives.build_archive_script(str(root), ["a.txt", "missing.txt"], str(dest))

    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, cwd=tmp_path)

    assert result.returncode != 0
    assert not dest.exists()
    assert list(tmp_path.glob("*.diskmap.*")) == []


def test_script_occupied_destination_exit_17_and_keeps_content(tmp_path, monkeypatch):
    root = tmp_path / "src"
    root.mkdir()
    (root / "a.txt").write_text("A")
    dest = tmp_path / "bundle.tar.gz"
    dest.write_text("DO NOT TOUCH")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_mv = bin_dir / "mv"
    fake_mv.write_text(
        "#!/bin/sh\n"
        '[ -e "$4" ] || [ -L "$4" ] || exec /usr/bin/mv "$@"\n'
        "exit 1\n"
    )
    fake_mv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    script = archives.build_archive_script(str(root), ["a.txt"], str(dest))
    result = subprocess.run(["sh", "-c", script], capture_output=True, text=True, cwd=tmp_path)

    assert result.returncode == 17
    assert "already exists" in result.stderr
    assert dest.read_text() == "DO NOT TOUCH"
    assert list(tmp_path.glob("*.diskmap.*")) == []


def test_cancelled_archive_creation_leaves_no_temp_file(tmp_path, monkeypatch):
    """Regression: dash skips the EXIT trap on signal-exit; cleanup must be in the trap."""
    root = tmp_path / "src"
    root.mkdir()
    (root / "a.txt").write_text("A")
    dest = tmp_path / "bundle.tar.gz"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "tar-started"
    fake_tar = bin_dir / "tar"
    fake_tar.write_text(f"#!/bin/sh\n: > {str(marker)!r}\nexec sleep 30\n")
    fake_tar.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])

    script = archives.build_archive_script(str(root), ["a.txt"], str(dest))
    proc = subprocess.Popen(["sh", "-c", script], start_new_session=True, cwd=tmp_path)
    deadline = time.monotonic() + 3
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists()

    os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    proc.wait(timeout=5)

    assert not dest.exists()
    assert list(tmp_path.glob("*.diskmap.*")) == []


@pytest.mark.parametrize(
    ("setup", "fragment"),
    [
        ("outside_dest", "архив должен находиться внутри"),
        ("outside_source", "источник находится за пределами"),
        ("ctl_dest", "путь архива содержит управляющие символы"),
        ("dangling_dest", "файл уже существует"),
        ("missing_source", "объект больше не существует"),
        ("missing_parent", "каталог назначения не существует"),
    ],
)
def test_create_archive_validations(tmp_path, monkeypatch, setup, fragment):
    monkeypatch.setattr(archives, "MOUNT", str(tmp_path))
    monkeypatch.setattr(archives, "SSH_HOST", "")
    source = tmp_path / "data.txt"
    source.write_text("payload")
    dest = tmp_path / "out.tar.gz"
    sources = [(str(source), False)]

    if setup == "outside_dest":
        dest = tmp_path.parent / "elsewhere.tar.gz"
    elif setup == "outside_source":
        sources = [(str(tmp_path.parent / "elsewhere.txt"), False)]
    elif setup == "ctl_dest":
        dest = tmp_path / "bad\nname.tar.gz"
    elif setup == "dangling_dest":
        dest.symlink_to(str(tmp_path / "nowhere"))
    elif setup == "missing_source":
        source.unlink()
    elif setup == "missing_parent":
        dest = tmp_path / "no-such-dir" / "out.tar.gz"

    message = archives.create_archive(sources, str(dest))

    assert fragment in message


def test_archive_layout_rejects_root_relative_and_empty():
    with pytest.raises(ValueError, match="некорректный путь"):
        archives.archive_layout([("/", True)])
    with pytest.raises(ValueError, match="некорректный путь"):
        archives.archive_layout([("relative/file", False)])
    with pytest.raises(ValueError, match="не выбраны"):
        archives.archive_layout([])


def test_archive_layout_parent_covers_child_regardless_of_order(tmp_path):
    parent = tmp_path / "photos"
    child = parent / "one.jpg"
    base, members, top = archives.archive_layout(
        [(str(child), False), (str(parent), True)]
    )
    assert base == str(tmp_path)
    assert members == ["photos"]
    assert top == [(str(parent), True)]


@pytest.mark.parametrize(
    ("kind", "tools", "flag"),
    [
        ("zip", {"unzip"}, "-n"),
        ("zip", {"7z"}, "-aos"),
        ("rar", {"unrar"}, "-o-"),
        ("rar", {"unar"}, "-s"),
        ("7z", {"7z"}, "-aos"),
        ("zip", {"bsdtar"}, "-k"),
    ],
)
def test_pick_extractor_always_uses_no_overwrite_flag(monkeypatch, kind, tools, flag):
    monkeypatch.setattr(
        archives.shutil, "which", lambda name: f"/usr/bin/{name}" if name in tools else None
    )
    build, ok_rcs = archives.pick_extractor(kind)
    argv = build("/a/archive", "/dest")
    assert flag in argv
    assert isinstance(ok_rcs, tuple)


def test_pick_extractor_missing_tool_hint(monkeypatch):
    monkeypatch.setattr(archives.shutil, "which", lambda name: None)
    build, hint = archives.pick_extractor("rar")
    assert build is None
    assert "нужна программа" in hint
