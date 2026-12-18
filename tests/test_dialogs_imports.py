"""Regression tests for helpers imported by the dialogs module."""


def test_dialogs_can_access_scroll_helper():
    from diskmap_lib import dialogs

    assert dialogs.scroll(0, 0, 5) == 0
    assert dialogs.scroll(8, 0, 5) == 4
    assert dialogs.scroll(4, 2, 5) == 2
    assert dialogs.scroll(4, 8, 5) == 4
