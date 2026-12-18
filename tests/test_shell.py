"""Tests for launching an interactive shell from the directory browser."""

import shlex

from diskmap_lib.ops import files as file_ops


def test_open_shell_uses_local_shell_and_selected_directory(monkeypatch):
    calls = []
    monkeypatch.setattr(file_ops, "SSH_HOST", "")
    monkeypatch.setenv("SHELL", "/usr/bin/fish")
    monkeypatch.setattr(
        file_ops,
        "run_in_terminal",
        lambda stdscr, argv, cwd=None: calls.append((argv, cwd)) or (0, ""),
    )

    assert file_ops.open_shell(object(), "/mnt/photos/2026") == ""

    assert calls == [(["/usr/bin/fish"], "/mnt/photos/2026")]
    assert file_ops.AUTO_RESCAN == ["✔ shell закрыт; перечитываю каталог"]


def test_open_shell_starts_interactive_remote_shell_and_quotes_directory(monkeypatch):
    calls = []
    directory = "/mnt/media/O'Brien; $(touch should-not-run)"
    monkeypatch.setattr(file_ops, "SSH_HOST", "test-host")
    monkeypatch.setattr(
        file_ops,
        "run_in_terminal",
        lambda stdscr, argv, cwd=None: calls.append((argv, cwd)) or (0, ""),
    )

    assert file_ops.open_shell(object(), directory) == ""

    argv, cwd = calls[0]
    assert argv[:4] == ["ssh", "-tt", *file_ops.SSH_OPTS[:2]]
    assert argv[-2] == "test-host"
    assert argv[-1] == (
        f"cd {shlex.quote(directory)} && exec \"${{SHELL:-/bin/sh}}\""
    )
    assert cwd is None
    assert file_ops.AUTO_RESCAN == ["✔ удалённый shell закрыт; перечитываю каталог"]


def test_open_shell_returns_launch_error_without_rescanning(monkeypatch):
    monkeypatch.setattr(file_ops, "SSH_HOST", "")
    monkeypatch.setattr(
        file_ops, "run_in_terminal",
        lambda *args, **kwargs: (None, "не найдена программа: /bin/sh"),
    )

    assert file_ops.open_shell(object(), "/mnt/photos") == "не найдена программа: /bin/sh"
    assert file_ops.AUTO_RESCAN == []
