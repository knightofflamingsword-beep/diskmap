"""Совместимый публичный фасад файловых операций diskmap.

Реализация разделена на diskmap_lib.ops.*; этот модуль сохраняет прежний
набор импортируемых имён для приложения и внешних пользователей.
"""
from .common import *
from .media import play, view_many
from .archives import extracting_now
from .tree import sort_items
from .dialogs import confirm_lines, confirm_rename, prompt_edit, run_in_terminal
from .ops.files import *
from .ops.rename import *
from .ops.transfer import *
from .ops.move import *
from .ops.copy import *
from .ops.delete import *
