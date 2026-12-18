"""Tests for accumulating independent selection ranges in the browser."""

from diskmap_lib import app as app_module


def test_selection_commit_accumulates_separate_ranges():
    selected = set()
    first = (('photos',), ('photos', 'one.jpg'))
    second = (('docs', 'readme.txt'), ('videos', 'clip.mp4'))

    assert app_module.selection_commit(selected, first) == 2
    assert app_module.selection_commit(selected, second) == 4
    assert selected == set(first + second)


def test_selection_commit_does_not_duplicate_items():
    selected = {('photos', 'one.jpg')}

    count = app_module.selection_commit(
        selected, [('photos', 'one.jpg'), ('docs', 'readme.txt')]
    )

    assert count == 2


def test_selection_ordered_follows_tree_order_not_selection_history():
    first = ('z-folder', 'last.txt')
    second = ('a-folder', 'first.txt')
    order = [second, ('m-folder', 'middle.txt'), first]
    selected = {first, second}

    assert app_module.selection_ordered(order, selected) == [second, first]


def test_selection_toggle_adds_and_removes_single_path():
    selected = set()
    path = ('photos', 'one.jpg')

    assert app_module.selection_toggle(selected, path) is True
    assert path in selected
    assert app_module.selection_toggle(selected, path) is False
    assert path not in selected
