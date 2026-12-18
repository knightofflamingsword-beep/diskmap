"""Общие настройки, проверки и состояние операций передачи."""
from ..common import *

KEY_MOVE = ("m",)
# -rlt: данные, симлинки, время. Владельца и права не трогаем — на exFAT/NTFS они вызывают
# ошибки. Для ext4 можно задать DISKMAP_RSYNC_OPTS="-a".

RSYNC_OPTS = env_split("DISKMAP_RSYNC_OPTS", "-rlt") or ["-rlt"]

# Глобальные опции используются и перемещением, и копированием. Не позволяем
# пользовательским параметрам удалять содержимое назначения или менять команду
# на удалённой стороне. Удаление источников разрешено только для штатного m.

RSYNC_SOURCE_REMOVAL_OPTIONS = {"--remove-source-files", "--remove-sent-files"}

RSYNC_BLOCKED_OPTIONS = RSYNC_SOURCE_REMOVAL_OPTIONS | {
    "--rsync-path", "--remote-option",
}

def rsync_option_error(options=None, *, allow_source_removal=False, operation="копирования"):
    """Текст ошибки для опасных глобальных опций rsync, иначе ''."""
    options = RSYNC_OPTS if options is None else options
    blocked = set(RSYNC_BLOCKED_OPTIONS)
    if allow_source_removal:
        blocked.difference_update(RSYNC_SOURCE_REMOVAL_OPTIONS)
    bad = []
    for option in options:
        name = option.split("=", 1)[0].lower()
        short_remote_option = (option.startswith("-") and not option.startswith("--")
                               and "M" in option[1:])
        blocked_long_prefix = (name.startswith("--") and any(
            candidate.startswith(name) for candidate in (*blocked, "--delete")
        ))
        if (name in blocked or name.startswith("--delete")
                or blocked_long_prefix or short_remote_option):
            bad.append(option)
    if not bad:
        return ""
    shown = ", ".join(dict.fromkeys(bad[:4]))
    more = f" и ещё {len(bad) - 4}" if len(bad) > 4 else ""
    return (f"опасные опции rsync для {operation}: {shown}{more}; "
            "уберите их из DISKMAP_RSYNC_OPTS")

def copy_option_error(options=None):
    """Текст ошибки, если глобальные опции rsync небезопасны для копирования."""
    return rsync_option_error(options, operation="копирования")

PARTIAL_DIR = ".rsync-partial"           # недокачанное лежит тут, а не под настоящим именем

MOVE_LEFT = "__diskmap_left__"

MOVE_FAST = "__diskmap_fast__"
MOVE_FAST_ITEM = "__diskmap_fast_item__"
MOVE_RSYNC_SOURCE = "__diskmap_rsync_source__"
MOVE_RSYNC_ITEM = "__diskmap_rsync_item__"

PROG_RE = re.compile(r"^\s*([\d,]+)B?\s+(\d+)%")

RSYNC_SUMMARY_RE = re.compile(r"^(?:sent [\d,]+ bytes\s+received |total size is )")

SKIP_LINES = ("sending incremental file list", "building file list", "created directory ")

def is_rsync_status_line(line):
    """Отличает служебные строки rsync от имён файлов с похожими префиксами."""
    return (line in SKIP_LINES[:1]
            or line.startswith(SKIP_LINES[1:])
            or bool(RSYNC_SUMMARY_RE.match(line)))

def moving_now():
    return any(j["state"] == "run" and j.get("kind") == "move" for j in JOBS)

def has_ctl(s):
    return any(c in s for c in "\n\r\t")

def node_at(tree, path):
    node = tree
    for part in path:
        node = node[part]
    return node

def copying_now():
    return any(j["state"] == "run" and j.get("kind") == "copy" for j in JOBS)

def deleting_now():
    return any(j["state"] == "run" and j.get("kind") == "delete" for j in JOBS)

def copy_argv(sources, dest):
    """Команда rsync: источники (на сервере или локально) → папка dest на этом ПК.
    -s: пути с пробелами и кавычками не разбираются удалённым shell.
    Ничего не перезаписываем; недокачанное лежит в PARTIAL_DIR и докачивается."""
    option_error = copy_option_error()
    if option_error:
        raise ValueError(option_error)
    argv = ["rsync", *RSYNC_OPTS, "--one-file-system", "-s", "--no-inc-recursive",
            "--info=progress2,name1", "--outbuf=N",
            "--ignore-existing", f"--partial-dir={PARTIAL_DIR}"]
    if SSH_HOST:
        ssh = ["ssh", *SSH_OPTS, "-o", "ServerAliveInterval=15",
               "-o", "ServerAliveCountMax=4"]
        argv += ["-e", shlex.join(ssh)]
        sources = [f"{SSH_HOST}:{s}" for s in sources]
    return [*argv, "--", *sources, dest.rstrip("/") + "/"]
