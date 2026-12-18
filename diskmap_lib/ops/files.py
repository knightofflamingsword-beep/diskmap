"""Открытие файлов, редакторы, буфер обмена и выбор объектов."""
from ..common import *
from ..media import play, view_many
from ..archives import extracting_now, archive_layout, create_archive
from ..tree import sort_items
from .transfer import node_at
from ..dialogs import confirm_lines, confirm_rename, prompt_edit, run_in_terminal

def files_under(node, path):
    """Все файлы (листья) внутри узла дерева."""
    for name, child in sort_items(node, path):
        p = path + (name,)
        if child is None:
            yield p
        else:
            yield from files_under(child, p)

def archive_multidisk_conflict(paths, disks):
    """Первый выбранный путь, существующий на нескольких дисках; иначе None.

    Архивирование пока принимает один физический источник на относительный путь.
    Не разрешаем молча архивировать только копию с первого диска.
    """
    for path in paths:
        if len(disks.get(path, ())) > 1:
            return path
    return None


def pick(rows, lo, hi, disks, dirs=False):
    """[(path, disk)] из выделенных строк. По умолчанию — только файлы, папки
    раскрываются рекурсивно; dirs=True — строки как есть (для копирования путей)."""
    out, seen = [], set()
    for p, _, _, child in rows[lo:hi + 1]:
        cand = [p] if (child is None or dirs) else files_under(child, p)
        for q in cand:
            disk = first_disk(disks, q)
            if disk and q not in seen:
                seen.add(q)
                out.append((q, disk))
    return out

def open_picked(stdscr, picked):
    """picked: [(path, disk)] — раскладываем по типам и запускаем."""
    media, images, texts, skipped = [], [], [], []
    for path, disk in picked:
        name, e = path[-1], ext(path[-1])
        item = (full_path(path, disk), name, disk)
        if e in MEDIA_EXT:
            media.append(item)
        elif e in IMAGE_EXT:
            images.append(item)
        elif e in TXT_EXT:
            texts.append(item)
        else:
            skipped.append(name)
    msgs = []
    edited = False
    if media:
        msgs.append(play(media))
    if images:
        msgs.append(view_many(stdscr, images))
    if texts:
        # Успешное редактирование само запросит пересканирование через AUTO_RESCAN.
        result = edit_text_files(stdscr, texts)
        if result:
            msgs.append(result)
        else:
            edited = True
    if len(skipped) == 1 and not msgs:
        msgs.append(f"{skipped[0]}: не похоже на поддерживаемый тип")
    elif skipped:
        msgs.append(f"пропущено: {len(skipped)}")
    if msgs:
        return "; ".join(msg for msg in msgs if msg)
    return "" if edited else "нечего открывать"

# ---------- буфер обмена ----------

def clip_command():
    """Команда буфера обмена: из DISKMAP_CLIP или первая установленная из известных."""
    if CLIP_CMD:
        try:
            return shlex.split(CLIP_CMD) or None
        except ValueError:                     # незакрытая кавычка в DISKMAP_CLIP
            return None
    x11 = [["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]]
    wayland = [["wl-copy"]]
    order = wayland + x11 if os.environ.get("WAYLAND_DISPLAY") else x11 + wayland
    for argv in order:
        if shutil.which(argv[0]):
            return argv
    return None

def to_clipboard(text):
    """Кладёт текст в буфер машины, где запущен diskmap. '' — успех, иначе причина."""
    argv = clip_command()
    if not argv:
        return "нет программы буфера обмена: нужен xclip, xsel или wl-copy"
    # stderr — в файл, не в pipe: xclip/wl-copy форкаются и держат дескриптор,
    # из-за чего чтение pipe могло бы никогда не закончиться
    err_file, err_path = temp_log("clip-")
    try:
        p = subprocess.run(argv, input=text.encode("utf-8", "surrogateescape"),
                           stdout=subprocess.DEVNULL, stderr=err_file,
                           timeout=CLIP_TIMEOUT, start_new_session=True)
    except FileNotFoundError:
        return f"не найдена программа: {argv[0]}"
    except subprocess.TimeoutExpired:
        return f"{argv[0]}: не ответил за {CLIP_TIMEOUT:.0f} с"
    except OSError as e:
        return f"буфер обмена: {e}"
    finally:
        if err_file is not subprocess.DEVNULL:
            err_file.close()
    msg = ""
    if p.returncode:
        hint = _error_line(err_path) if err_path else ""
        msg = f"{argv[0]}: " + (hint or f"код {p.returncode}")
    if err_path:
        _unlink(err_path)
    return msg

def copy_paths(picked):
    """picked: [(path, disk)] — пути в буфер обмена, по одному на строку."""
    if not picked:
        return "нечего копировать"
    lines = [full_path(p, disk) for p, disk in picked]
    err = to_clipboard("\n".join(lines))
    if err:
        return err
    return f"📋 {lines[0]}" if len(lines) == 1 else f"📋 {len(lines)} путей в буфере обмена"

# ---------- переименование ----------

def editor_argv():
    """Локальный редактор: DISKMAP_EDITOR → VISUAL → EDITOR → vim."""
    for var in ("DISKMAP_EDITOR", "VISUAL", "EDITOR"):
        argv = env_split(var)                  # битые кавычки — пропускаем переменную
        if argv:
            return argv
    return ["vim"]

def remote_editor_argv():
    """Редактор на SSH-хосте. По умолчанию nano; настройка: DISKMAP_REMOTE_EDITOR."""
    raw = os.environ.get("DISKMAP_REMOTE_EDITOR", "").strip()
    if not raw:
        return ["nvim"], ""
    try:
        argv = shlex.split(raw)
    except ValueError as e:
        return None, f"DISKMAP_REMOTE_EDITOR: {e}"
    if not argv:
        return None, "DISKMAP_REMOTE_EDITOR: команда редактора пуста"
    return argv, ""

def edit_text_files(stdscr, items):
    """Открывает .txt непосредственно на сервере через SSH -tt, без локальной копии.

    items: [(remote_path, name, disk)]. Для локального режима запускает редактор напрямую.
    После выхода перечитывает дерево: редактор мог изменить размер и mtime файла.
    """
    if not items:
        return "нечего редактировать"
    paths = [remote for remote, _, _ in items]
    if SSH_HOST:
        editor, error = remote_editor_argv()
        if error:
            return error
        # SSH передаёт remote command удалённой оболочке одной строкой. Каждый аргумент,
        # включая имена с пробелами, кавычками, '$', ';', '#' и т.п., shell-экранируется.
        remote_cmd = "exec " + shlex.join([*editor, *paths])
        argv = ["ssh", "-tt", *SSH_OPTS, SSH_HOST, remote_cmd]
        label = "удалённый редактор"
    else:
        editor = editor_argv()
        argv = [*editor, *paths]
        label = "редактор"

    rc, error = run_in_terminal(stdscr, argv)
    if error:
        return error
    if rc:
        note = f"⚠ {label} завершился с кодом {rc}; перечитываю каталог"
    else:
        note = f"✔ {label} закрыт; перечитываю каталог"
    AUTO_RESCAN.append(note)
    return ""

def open_shell(stdscr, directory):
    """Открывает интерактивный shell в выбранном каталоге локально или по SSH.

    Для удалённой стороны shell запускается после cd внутри SSH-сеанса с TTY.
    После выхода дерево перечитывается: shell мог изменить содержимое каталога.
    """
    if SSH_HOST:
        remote_cmd = f"cd {shlex.quote(directory)} && exec \"${{SHELL:-/bin/sh}}\""
        argv = ["ssh", "-tt", *SSH_OPTS, SSH_HOST, remote_cmd]
        cwd = None
        label = "удалённый shell"
    else:
        argv = [os.environ.get("SHELL") or "/bin/sh"]
        cwd = directory
        label = "shell"

    rc, error = run_in_terminal(stdscr, argv, cwd=cwd)
    if error:
        return error
    if rc:
        AUTO_RESCAN.append(f"⚠ {label} завершился с кодом {rc}; перечитываю каталог")
    else:
        AUTO_RESCAN.append(f"✔ {label} закрыт; перечитываю каталог")
    return ""

def archive_items(stdscr, tree, picked):
    """Создаёт один tar.gz для текущей строки или Visual-выделения."""
    if extracting_now():
        return "идёт фоновая задача — создание архива недоступно (x — остановить)"
    if not picked:
        return "нечего архивировать"
    conflict = type_conflict_message(
        (path for path, _disk in picked), "архивирование"
    )
    if conflict:
        return conflict

    sources = []
    for path, disk in picked:
        if not disk:
            return f"{path[-1]}: не найден диск"
        try:
            is_dir = isinstance(node_at(tree, path), dict)
        except (KeyError, TypeError):
            return f"{path[-1]}: объект больше не найден в дереве"
        sources.append((full_path(path, disk), is_dir))

    try:
        _, members, top = archive_layout(sources)
    except (TypeError, ValueError) as e:
        return str(e)
    first = top[0][0]
    base = posixpath.dirname(first)
    default_name = posixpath.basename(first) + ".tar.gz" if len(top) == 1 else "archive.tar.gz"
    default_path = posixpath.join(base, default_name)

    entered = prompt_edit(
        stdscr, "Создать tar.gz: ", default_path, completion_base=base
    )
    if entered is None or not entered:
        return "создание архива отменено"
    destination = posixpath.normpath(
        entered if posixpath.isabs(entered) else posixpath.join(base, entered)
    )
    return create_archive(top, destination)


def edit_names(stdscr, names):
    """Редактор со списком имён (по строке). → (строки, '') или (None, ошибка)."""
    argv = editor_argv()
    try:
        fd, path = tempfile.mkstemp(dir=cache_dir(), prefix="rename-", suffix=".txt")
    except (OSError, RuntimeError) as e:
        return None, f"кэш недоступен: {e}"
    with os.fdopen(fd, "wb") as f:
        f.write(("\n".join(names) + "\n").encode("utf-8", "surrogateescape"))
    rc, error = run_in_terminal(stdscr, [*argv, path])
    if error:
        _unlink(path)
        return None, error
    try:
        with open(path, "rb") as f:
            text = f.read().decode("utf-8", "surrogateescape")
    except OSError as e:
        return None, f"не удалось прочитать список: {e}"
    finally:
        _unlink(path)
    if rc:
        return None, f"{argv[0]}: код {rc} — переименование отменено"
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()                            # последний перевод строки — не пустая строка
    return lines, ""
