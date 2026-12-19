"""Characterization tests for the existing curses browser loop.

These tests intentionally exercise the private _browse loop before it is split
into rendering, key handling, and effects. FakeScreen avoids a real terminal.
"""

from diskmap_lib import app as app_module


class FakeScreen:
    """Small deterministic curses-screen substitute."""

    def __init__(self, keys):
        self._keys = iter(keys)

    def getmaxyx(self):
        return 24, 80

    def erase(self):
        pass

    def refresh(self):
        pass

    def timeout(self, _milliseconds):
        pass

    def getkey(self):
        return next(self._keys)


class FakePreview:
    on = False

    def request(self, *_args, **_kwargs):
        pass

    def tick(self, *_args, **_kwargs):
        pass

    def pending(self):
        return False

    def hide(self):
        pass

    def reset(self):
        pass


def run_browser(monkeypatch, keys, *, prompt_value=None, rename_lock=None, archiving=False):
    """Run a bounded browser interaction and collect the frames/footer messages."""
    frames = []
    footers = []

    tree = {"folder": {"a.txt": None, "b.txt": None}}
    disks = {
        ("folder",): {"disk1"},
        ("folder", "a.txt"): {"disk1"},
        ("folder", "b.txt"): {"disk1"},
    }

    def draw_rows(_screen, rows, *args, **kwargs):
        frames.append(
            {
                "paths": [row[0] for row in rows],
                "cur": args[2],
                "lo": args[3],
                "hi": args[4],
                "selected": set(kwargs.get("selected_paths", ())),
            }
        )

    monkeypatch.setattr(app_module, "draw_rows", draw_rows)
    monkeypatch.setattr(
        app_module,
        "add_line",
        lambda _screen, _line, message: footers.append(message),
    )
    monkeypatch.setattr(app_module, "PV", FakePreview())
    monkeypatch.setattr(app_module, "get_mounted_disks", lambda: ["disk1"])
    monkeypatch.setattr(app_module, "take_notes", lambda: [])
    monkeypatch.setattr(app_module, "extracting_now", lambda: False)
    monkeypatch.setattr(app_module, "playing_now", lambda: False)
    monkeypatch.setattr(app_module, "extract_status", lambda _width: "")
    monkeypatch.setattr(app_module, "archiving_now", lambda: archiving)
    monkeypatch.setattr(app_module, "rename_block_reason", lambda: rename_lock)
    monkeypatch.setattr(app_module, "confirm_quit", lambda *_args: True)
    monkeypatch.setattr(app_module, "prompt", lambda *_args: prompt_value)

    screen = FakeScreen(keys)
    result = app_module._browse(
        screen,
        tree,
        disks,
        {},
        {},
        {"open": [["folder"]], "cur": ["folder", "a.txt"]},
        {},
        known_disks={"disk1"},
    )
    return result, frames, footers


def test_browser_navigation_moves_the_cursor(monkeypatch):
    result, frames, _footers = run_browser(monkeypatch, ["j", "q"])

    assert result is None
    assert frames[-1]["cur"] == 2
    assert frames[-1]["paths"][frames[-1]["cur"]] == ("folder", "b.txt")


def test_browser_range_and_space_selection_keep_existing_semantics(monkeypatch):
    _result, frames, _footers = run_browser(monkeypatch, ["v", "j", "v", " ", "q"])

    assert any(frame["lo"] == 1 and frame["hi"] == 2 for frame in frames)
    # The committed range initially contains both files; Space then unmarks b.txt.
    assert any(
        frame["selected"] == {("folder", "a.txt"), ("folder", "b.txt")}
        for frame in frames
    )
    assert frames[-1]["selected"] == {("folder", "a.txt")}


def test_browser_filter_keeps_matching_file_and_ancestor(monkeypatch):
    _result, frames, _footers = run_browser(
        monkeypatch, ["/", "q"], prompt_value="b.txt"
    )

    assert frames[-1]["paths"] == [
        ("folder",),
        ("folder", "b.txt"),
    ]


def test_browser_blocks_rename_while_an_operation_is_active(monkeypatch):
    _result, _frames, footers = run_browser(
        monkeypatch, ["R", "q"], rename_lock="идёт перемещение"
    )

    assert any("идёт перемещение" in message for message in footers)


def test_browser_blocks_source_changes_while_archiving(monkeypatch):
    _result, _frames, footers = run_browser(
        monkeypatch, ["a", "q"], archiving=True
    )

    assert any("идёт создание архива" in message for message in footers)
