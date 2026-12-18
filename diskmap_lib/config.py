#!/usr/bin/env python3
"""diskmap — TUI-браузер папок на дисках (локально или по SSH)."""
import curses
import hashlib
import json
import locale
import os
import posixpath
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

os.environ.setdefault("ESCDELAY", "25")
try:
    locale.setlocale(locale.LC_ALL, "")
except locale.Error:
    pass                                   # локаль недоступна — работаем с C


def env_choice(name, allowed, default):
    value = os.environ.get(name, default).strip().lower()
    return value if value in allowed else default


def env_num(name, default, cast=float):
    """Число из переменной окружения; мусор или пусто — значение по умолчанию."""
    try:
        return cast(os.environ.get(name, "").strip() or default)
    except ValueError:
        return cast(default)


def env_split(name, default=""):
    """shlex.split переменной окружения; незакрытая кавычка — пустой список."""
    try:
        return shlex.split(os.environ.get(name, default))
    except ValueError:
        return []


SSH_HOST = os.environ.get("DISKMAP_HOST", "raspberry")
MOUNT_DIR = os.environ.get("DISKMAP_MOUNT", "/mnt")
MOUNT = MOUNT_DIR.rstrip("/")
EXCLUDE = {"lost+found", "_next"}
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
MPV_FLAGS = ["--cache=yes", "--demuxer-max-bytes=300MiB", "--demuxer-max-back-bytes=150MiB"]
MPV_EXTRA = env_split("DISKMAP_MPV_OPTS")   # свои опции mpv

STREAM = env_choice("DISKMAP_STREAM", ("sftp", "cat"), "sftp")
PLAYLIST_MODE = env_choice("DISKMAP_PLAYLIST", ("m3u", "argv"), "m3u")

CLIP_CMD = os.environ.get("DISKMAP_CLIP", "").strip()   # своя команда буфера обмена
CLIP_TIMEOUT = env_num("DISKMAP_CLIP_TIMEOUT", 5)

CMD_TIMEOUT = env_num("DISKMAP_TIMEOUT", 0) or None   # 0 = без таймаута
FETCH_TIMEOUT = env_num("DISKMAP_FETCH_TIMEOUT", 120)
CACHE_LIMIT = env_num("DISKMAP_CACHE_MB", 200, int) * 1024 * 1024
CACHE_AGE = 7 * 86400
TEMP_PREFIXES = (".part-", "log-", "playlist-", "clip-", "rename-")
KEEP_LOG = bool(os.environ.get("DISKMAP_KEEP_LOG"))   # сохранять логи mpv для разбора

# Постоянный журнал операций. Можно переопределить путь через DISKMAP_LOG;
# DISKMAP_LOG=off отключает его.
_log_setting = os.environ.get("DISKMAP_LOG", "").strip()
if _log_setting.lower() in {"off", "none", "0"}:
    LOG_FILE = None
elif _log_setting:
    LOG_FILE = os.path.abspath(os.path.expanduser(_log_setting))
else:
    _state_home = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    LOG_FILE = os.path.join(_state_home, "diskmap", "diskmap.log")

EXTRACT_DEFAULT = os.environ.get("DISKMAP_EXTRACT", "~/Downloads")   # папка для распаковки

PREVIEW_MAX = env_num("DISKMAP_PREVIEW_MB", 10, int) * 1024 * 1024   # лимит размера
PREVIEW_DELAY = 0.25                                       # debounce, сек
PREVIEW_OUT = os.environ.get("DISKMAP_PREVIEW_OUT", "")    # kitty / sixel / x11 / wayland …
PREVIEW_FRAC = 0.6                                         # доля ширины под дерево
PREVIEW_SEEK = os.environ.get("DISKMAP_PREVIEW_SEEK", "50%").strip()   # "50%" или секунды
THUMB_TAG = "thumb" + re.sub(r"\W", "", PREVIEW_SEEK) + "-"            # смена настройки — новый кэш
PREVIEW_VIDEO_TIMEOUT = env_num("DISKMAP_PREVIEW_VIDEO_TIMEOUT", 30)

NO_COLOR = bool(os.environ.get("NO_COLOR"))        # NO_COLOR=1 — только маркеры, без атрибутов
BOLD = bool(os.environ.get("DISKMAP_BOLD"))        # DISKMAP_BOLD=1 — вернуть жирность
ATTR_SEL = 0                                       # строка под курсором
ATTR_VIS = 0                                       # строка в визуальном выделении
ATTR_DIR = 0                                       # каталог

TXT_EXT = {"txt", "md"}
MEDIA_EXT = {
    "mkv", "mp4", "webm", "avi", "mov", "m4v", "ts", "m2ts", "wmv", "flv", "mpg",
    "mpeg", "ogv", "mp3", "flac", "ogg", "opus", "m4a", "wav", "aac", "wma", "ape", "mka",
}
IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tiff", "tif"}
AUDIO_EXT = {"mp3", "flac", "ogg", "opus", "m4a", "wav", "aac", "wma", "ape", "mka"}
VIDEO_EXT = MEDIA_EXT - AUDIO_EXT                 # для них показываем кадр через ffmpeg

EXIT_MARK = "__diskmap_rc__"
NOTES = []      # предупреждения последних команд
TYPE_CONFLICTS = {}  # относительный путь -> диски с файлом и каталогом одного имени
PLAYING = []    # процессы текущего воспроизведения
JOBS = []       # фоновые задачи: распаковка, перемещение, копирование и удаление
AUTO_RESCAN = []  # итоги фоновых изменений: после них дерево перечитывается само

TIMES = {}      # путь → (mtime, btime); у нескольких дисков: свежайший mtime, ранний btime
SORT_MODES = ("name", "mtime", "btime")
SORT_LABEL = {"name": "имя", "mtime": "изменён", "btime": "добавлен"}
SORT = {"mode": "name", "rev": False}
SORT_KEY = f"{SSH_HOST}:__sort__"

KEY_DOWN = ("j", "KEY_DOWN")
KEY_UP = ("k", "KEY_UP")
KEY_OPEN = ("l", "\n", "\r", "KEY_ENTER", "KEY_RIGHT")
KEY_BACK = ("h", "KEY_LEFT")
KEY_VIS = ("V", "v")

# ---------- мелкие помощники ----------
