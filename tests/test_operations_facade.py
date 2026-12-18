"""Compatibility tests for the public operations facade."""

from diskmap_lib import operations
from diskmap_lib.ops import copy, delete, files, move, rename, transfer


def test_operations_facade_reexports_split_implementation():
    assert operations.pick is files.pick
    assert operations.apply_renames is rename.apply_renames
    assert operations.copy_argv is transfer.copy_argv
    assert operations.move_items is move.move_items
    assert operations.start_copy is copy.start_copy
    assert operations.delete_items is delete.delete_items
