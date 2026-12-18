"""Regression tests for creating tar.gz archives from selected tree items."""

import subprocess
import tarfile
from types import SimpleNamespace

import pytest

from diskmap_lib import archives
from diskmap_lib.ops import files as file_ops


def test_archive_layout_deduplicates_descendants_of_selected_directory(tmp_path):
    root = tmp_path / 'disk'
    folder = root / 'photos'
    child = folder / 'one.jpg'
    other = root / 'notes.txt'
    sources = [(str(folder), True), (str(child), False), (str(other), False)]

    base, members, top = archives.archive_layout(sources)

    assert base == str(root)
    assert members == ['photos', 'notes.txt']
    assert top == [(str(folder), True), (str(other), False)]


def test_archive_layout_rejects_control_characters(tmp_path):
    source = str(tmp_path / 'bad\nname')
    with pytest.raises(ValueError, match='управляющие символы'):
        archives.archive_layout([(source, False)])


def test_archive_script_combines_sources_and_never_overwrites(tmp_path):
    root = tmp_path / 'source'
    root.mkdir()
    folder = root / "O'Brien ; $(touch marker)"
    folder.mkdir()
    (folder / 'one file.txt').write_text('one')
    (root / 'second.txt').write_text('two')
    destination = tmp_path / 'bundle.tar.gz'

    script = archives.build_archive_script(
        str(root), ["O'Brien ; $(touch marker)", 'second.txt'], str(destination)
    )
    result = subprocess.run(['sh', '-c', script], capture_output=True, text=True)

    assert result.returncode == 0
    assert destination.is_file()
    with tarfile.open(destination, 'r:gz') as archive:
        assert archive.getnames() == ["O'Brien ; $(touch marker)",
                                      "O'Brien ; $(touch marker)/one file.txt",
                                      'second.txt']
    assert not (tmp_path / 'marker').exists()

    before = destination.read_bytes()
    second_run = subprocess.run(['sh', '-c', script], capture_output=True, text=True)
    assert second_run.returncode != 0
    assert destination.read_bytes() == before


def test_create_archive_rejects_destination_inside_selected_folder(tmp_path, monkeypatch):
    folder = tmp_path / 'photos'
    folder.mkdir()
    monkeypatch.setattr(archives, 'MOUNT', str(tmp_path))
    monkeypatch.setattr(archives, 'SSH_HOST', '')

    message = archives.create_archive(
        [(str(folder), True)], str(folder / 'backup.tar.gz')
    )

    assert 'нельзя сохранить архив внутри выбранной папки' in message


def test_create_archive_starts_background_job_and_requests_rescan(tmp_path, monkeypatch):
    source = tmp_path / 'notes.txt'
    source.write_text('hello')
    destination = tmp_path / 'notes.tar.gz'
    monkeypatch.setattr(archives, 'MOUNT', str(tmp_path))
    monkeypatch.setattr(archives, 'SSH_HOST', '')
    monkeypatch.setattr(archives, 'temp_log', lambda *args: (subprocess.DEVNULL, None))
    monkeypatch.setattr(archives, 'verify_sources_mounted', lambda _sources: '')
    monkeypatch.setattr(archives, 'run', lambda *args, **kwargs: 'DESTINATION_OK')
    captured = {}

    class Process:
        def wait(self):
            return 0

    def fake_popen(argv, **kwargs):
        captured['argv'] = argv
        return Process()

    class InlineThread:
        def __init__(self, target, daemon=False):
            self.target = target

        def start(self):
            self.target()

    monkeypatch.setattr(archives.subprocess, 'Popen', fake_popen)
    monkeypatch.setattr(archives, 'threading', SimpleNamespace(Thread=InlineThread))

    message = archives.create_archive([(str(source), False)], str(destination))

    assert message == '📦 создаю notes.tar.gz (1 объектов)'
    assert captured['argv'][:2] == ['sh', '-c']
    assert archives.JOBS[-1]['state'] == 'done'
    assert archives.JOBS[-1]['kind'] == 'archive'
    assert archives.AUTO_RESCAN[-1] == f'✔ создан архив: {destination}'


def test_archive_items_passes_all_visual_rows_to_one_archive_prompt(monkeypatch):
    tree = {'docs': {'one.txt': None, 'two.txt': None}}
    captured = {}
    monkeypatch.setattr(file_ops, 'MOUNT', '/mnt/diskmap-tests')
    monkeypatch.setattr(file_ops, 'SSH_HOST', '')
    monkeypatch.setattr(file_ops, 'extracting_now', lambda: False)

    def fake_prompt(stdscr, label, initial, completion_base=None):
        captured['prompt'] = (label, initial, completion_base)
        return initial

    def fake_create(sources, destination):
        captured['sources'] = sources
        captured['destination'] = destination
        return 'started'

    monkeypatch.setattr(file_ops, 'prompt_edit', fake_prompt)
    monkeypatch.setattr(file_ops, 'create_archive', fake_create)

    result = file_ops.archive_items(
        object(), tree, [(('docs', 'one.txt'), 'disk'), (('docs', 'two.txt'), 'disk')]
    )

    assert result == 'started'
    assert captured['prompt'] == (
        'Создать tar.gz: ', '/mnt/diskmap-tests/disk/docs/archive.tar.gz',
        '/mnt/diskmap-tests/disk/docs'
    )
    assert captured['sources'] == [
        ('/mnt/diskmap-tests/disk/docs/one.txt', False),
        ('/mnt/diskmap-tests/disk/docs/two.txt', False),
    ]
    assert captured['destination'] == '/mnt/diskmap-tests/disk/docs/archive.tar.gz'


def test_archive_script_reports_mv_failure_without_false_collision(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    source = source_dir / "notes.txt"
    source.write_text("archive me")
    destination = tmp_path / "bundle.tar.gz"

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    fake_mv = bin_dir / "mv"
    fake_mv.write_text(
        '#!/bin/sh\necho "mv: Permission denied" >&2\nexit 1\n',
        encoding="utf-8",
    )
    fake_mv.chmod(0o755)

    script = archives.build_archive_script(
        str(source_dir), ["notes.txt"], str(destination)
    )
    env = __import__("os").environ.copy()
    env["PATH"] = str(bin_dir) + __import__("os").pathsep + env.get("PATH", "")
    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, env=env
    )

    assert result.returncode == 1
    assert "Permission denied" in result.stderr
    assert "archive destination already exists" not in result.stderr
    assert not destination.exists()
    assert not list(tmp_path.glob("bundle.tar.gz.diskmap.*"))
