"""Диалоги curses, поле ввода, меню и отрисовка строк дерева."""
from .common import *
from .media import PV
from .tree import fmt_date

def init_colors(stdscr):
    """Мягкая подсветка: фон всегда родной для терминала, без A_REVERSE."""
    global ATTR_SEL, ATTR_VIS, ATTR_DIR
    if NO_COLOR or not curses.has_colors():
        return
    try:
        curses.start_color()
        curses.use_default_colors()               # -1 = цвета терминала по умолчанию
        curses.init_pair(1, curses.COLOR_CYAN, -1)
        curses.init_pair(2, curses.COLOR_YELLOW, -1)
        stdscr.bkgd(" ", curses.color_pair(0))
    except curses.error:
        return
    bold = curses.A_BOLD if BOLD else 0
    ATTR_SEL = curses.color_pair(1) | bold
    ATTR_VIS = curses.color_pair(2) | bold
    ATTR_DIR = bold

# ---------- кэш и временные файлы ----------

def run_in_terminal(stdscr, argv, cwd=None):
    """Временно отдаёт терминал внешней программе и гарантированно восстанавливает curses.

    cwd задаёт рабочий каталог локальной программы. stdin/stdout/stderr наследуются
    от diskmap, поэтому SSH с -tt и полноэкранные программы получают настоящий TTY.
    Возвращает (код_выхода, ошибка_запуска).
    """
    PV.hide()                                  # картинка не должна перекрывать редактор
    curses.def_prog_mode()
    curses.endwin()                            # отдаём терминал внешней программе
    try:
        try:
            p = subprocess.run(argv, cwd=cwd)   # stdin/stdout — родной терминал
            return p.returncode, ""
        except FileNotFoundError:
            return None, f"не найдена программа: {argv[0]}"
        except OSError as e:
            return None, f"не удалось запустить: {e}"
    finally:
        curses.reset_prog_mode()
        curses.flushinp()
        stdscr.keypad(True)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        stdscr.clear()
        stdscr.refresh()

def confirm_rename(stdscr, items, disks):
    """Экран подтверждения: старое → новое [диски]. True — нажали y."""
    stdscr.timeout(-1)
    while True:
        h, w = stdscr.getmaxyx()
        room = max(h - 2, 1)
        stdscr.erase()
        for y, (path, new) in enumerate(items[:room]):
            ds = ", ".join(sorted(disks.get(path, ())))
            add_line(stdscr, y, f"{path[-1]}  →  {new}   [{ds}]")
        if len(items) > room:
            add_line(stdscr, room, f"…ещё {len(items) - room}")
        add_line(stdscr, h - 1, f"Переименовать {len(items)}? y — да, любая другая — отмена")
        stdscr.refresh()
        key = stdscr.getkey()
        if key != "KEY_RESIZE":
            return key in ("y", "Y")

def confirm_lines(stdscr, lines, question):
    """Экран подтверждения с произвольными строками. True — нажали y."""
    stdscr.timeout(-1)
    while True:
        h, _ = stdscr.getmaxyx()
        room = max(h - 2, 1)
        stdscr.erase()
        for y, line in enumerate(lines[:room]):
            add_line(stdscr, y, line)
        if len(lines) > room:
            add_line(stdscr, room, f"…ещё {len(lines) - room}")
        add_line(stdscr, h - 1, question)
        stdscr.refresh()
        key = stdscr.getkey()
        if key != "KEY_RESIZE":
            return key in ("y", "Y")

def show_message(stdscr, text):
    stdscr.erase()
    add_line(stdscr, 0, text)
    stdscr.refresh()

def show_error(stdscr, err):
    stdscr.timeout(-1)
    lines = str(err).splitlines()
    show_message(stdscr, f"Ошибка: {lines[0] if lines else 'неизвестная'}  (любая клавиша)")
    stdscr.getkey()

def prompt(stdscr, text):
    PV.hide()                                  # картинка не должна перекрывать ввод
    stdscr.timeout(-1)
    h, w = stdscr.getmaxyx()
    stdscr.move(h - 1, 0)
    stdscr.clrtoeol()
    add_line(stdscr, h - 1, text)
    curses.echo()
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    try:
        raw = stdscr.getstr(h - 1, min(len(text), max(w - 2, 0)), 1000)
        s = raw.decode(errors="surrogateescape")
    finally:
        curses.noecho()
        try:
            curses.curs_set(0)
        except curses.error:
            pass
    return s.strip()

def complete_path_component(text, pos, base):
    """Каталоги для Tab в поле назначения перемещения.

    Относительные пути разрешаются относительно base, абсолютные — как есть.
    Возвращает (matches, start, end, typed_prefix). Ищет только каталоги: поле
    назначения move_items всегда трактуется как каталог.
    """
    before = text[:pos]
    start = before.rfind("/") + 1
    parent_text = before[:start]
    typed = before[start:]

    end = text.find("/", pos)
    if end < 0:
        end = len(text)

    if any(not c.isprintable() for c in text[:pos]):
        return [], start, end, typed

    parent = posixpath.normpath(
        posixpath.join(base.rstrip("/") + "/", parent_text)
    ) if parent_text else posixpath.normpath(base)
    mount = posixpath.normpath(MOUNT or "/")
    inside_mount = parent == mount or parent.startswith(mount.rstrip("/") + "/")
    # Разрешаем пройти по абсолютному пути от / к MOUNT, например / -> /mnt,
    # но не показываем соседние каталоги за пределами разрешённого корня.
    ancestor_of_mount = parent != mount and mount.startswith(parent.rstrip("/") + "/")
    if not inside_mount and not ancestor_of_mount:
        return [], start, end, typed

    # NUL-разделитель сохраняет имена с пробелами и любыми обычными символами.
    # Управляющие символы намеренно отбрасываем: move_items их не принимает.
    cmd = (f"find -- {shlex.quote(parent)} -mindepth 1 -maxdepth 1 "
           "-type d -printf '%f\\0' 2>/dev/null || true")
    try:
        output = run(cmd, timeout=5)
    except RuntimeError as e:
        NOTES.append(f"Tab: {e}")
        return [], start, end, typed

    names = output.split("\0")
    matches = sorted({
        name for name in names
        if name
        and name.startswith(typed)
        and (typed.startswith(".") or not name.startswith("."))
        and all(c.isprintable() for c in name)
        and "/" not in name
        and (
            inside_mount
            or posixpath.normpath(posixpath.join(parent, name)) == mount
            or mount.startswith(posixpath.normpath(posixpath.join(parent, name)).rstrip("/") + "/")
        )
    }, key=str.casefold)
    return matches, start, end, typed

def completion_common_prefix(names):
    """Общий префикс имён каталогов; пустая строка для пустого списка."""
    return os.path.commonprefix(names) if names else ""

def completion_lines(names, width, height):
    """Компактный список совпадений для отображения над строкой ввода."""
    if not names or height <= 0:
        return []
    width = max(width, 8)
    lines, line = [], ""
    for name in names:
        item = name + "/"
        addition = item if not line else "  " + item
        if line and len(line) + len(addition) > width - 1:
            lines.append(line)
            line = item
        else:
            line += addition
    if line:
        lines.append(line)
    if len(lines) > height:
        hidden = sum(max(1, len(x.split("  "))) for x in lines[height - 1:])
        lines = lines[:height - 1] + [f"… ещё {hidden} каталогов"]
    return lines

def prompt_edit(stdscr, label, initial="", completion_base=None):
    """Ввод строки с готовым текстом: ←/→ и Ctrl-B/Ctrl-F, Home/End и Ctrl-A/Ctrl-E,
    Backspace, Delete и Ctrl-D, Ctrl-U — стереть до начала, Ctrl-W — слово, Ctrl-K — до
    конца, Ctrl-Y — вставить стёртое, Enter — принять, Esc — отмена. Если задан
    completion_base, Tab дополняет имена каталогов на локальной/удалённой стороне.
    Возвращает текст или None, если отменили."""
    PV.hide()                                  # картинка не должна перекрывать ввод
    stdscr.timeout(-1)
    try:
        curses.curs_set(1)
    except curses.error:
        pass
    buf, pos, start = list(initial), len(initial), 0
    kill = []                                  # последнее стёртое (для Ctrl-Y)
    last_tab = None                            # повторный Tab показывает варианты
    shown_matches, shown_message = None, ""
    try:
        while True:
            h, w = stdscr.getmaxyx()
            room = max(w - len(label) - 2, 1)
            start = max(0, min(start, pos))    # горизонтальная прокрутка за курсором
            if pos - start >= room:
                start = pos - room + 1
            # Дерево остаётся на stdscr. Подсказки выводим отдельным маленьким
            # окном над строкой ввода: оно перекрывает только нижние 4 строки,
            # а следующий stdscr.refresh() автоматически возвращает их фон.
            if shown_matches is not None:
                panel_limit = min(4, max(h - 2, 0))
                lines = completion_lines(shown_matches, w, panel_limit)
            elif shown_message:
                lines = [shown_message]
            else:
                lines = []

            # Восстанавливаем экранную основу (дерево) перед повторным выводом
            # панели: подсказки предыдущего нажатия не должны оставаться на экране.
            try:
                stdscr.touchwin()
            except curses.error:
                pass
            stdscr.move(h - 1, 0)
            stdscr.clrtoeol()
            add_line(stdscr, h - 1, label + "".join(buf[start:start + room]))
            try:
                stdscr.move(h - 1, min(len(label) + pos - start, w - 1))
            except curses.error:
                pass
            stdscr.refresh()

            if lines and h > 2:
                panel_h = min(len(lines), 4, h - 2)
                panel_y = h - 1 - panel_h
                try:
                    panel = curses.newwin(panel_h, w, panel_y, 0)
                    panel.erase()
                    for y, line in enumerate(lines[:panel_h]):
                        add_line(panel, y, line)
                    panel.noutrefresh()
                    # Панель не должна перемещать курсор из поля ввода.
                    curses.setsyx(h - 1, min(len(label) + pos - start, w - 1))
                    curses.doupdate()
                except curses.error:
                    # В очень маленьком/нестандартном терминале ввод важнее списка.
                    pass
            try:
                ch = stdscr.get_wch()
            except curses.error:
                continue
            except KeyboardInterrupt:          # Ctrl-C — как отмена
                return None
            if ch in ("\n", "\r") or ch == curses.KEY_ENTER:
                value = "".join(buf)
                # Пути могут законно начинаться/заканчиваться пробелами.
                return value if completion_base is not None else value.strip()
            if ch == "\x1b":
                return None
            if ch == "\t" and completion_base is not None:
                current = "".join(buf)
                matches, comp_start, comp_end, typed = complete_path_component(
                    current, pos, completion_base)
                if not matches:
                    shown_matches, shown_message = None, "нет подходящих каталогов"
                    last_tab = None
                    continue

                signature = (current, pos, tuple(matches))
                if len(matches) == 1:
                    replacement = matches[0]
                    tail = current[comp_end:]
                    if not tail.startswith("/"):
                        replacement += "/"
                    updated = current[:comp_start] + replacement + tail
                    buf, pos = list(updated), comp_start + len(replacement)
                    shown_matches, shown_message, last_tab = None, "", None
                else:
                    common = completion_common_prefix(matches)
                    if len(common) > len(typed):
                        tail = current[comp_end:]
                        updated = current[:comp_start] + common + tail
                        buf, pos = list(updated), comp_start + len(common)
                        last_tab = (updated, pos, tuple(matches))
                        shown_matches, shown_message = None, ""
                    elif last_tab == signature:
                        shown_matches, shown_message = matches, ""
                    else:
                        # Как в Bash: первый Tab оставляет общий префикс,
                        # повторный Tab показывает список вариантов.
                        shown_matches, shown_message = None, ""
                        last_tab = signature
                continue
            if ch != "\t":
                last_tab = None
                shown_matches, shown_message = None, ""
            if ch in ("\x7f", "\b") or ch == curses.KEY_BACKSPACE:
                if pos:
                    del buf[pos - 1]
                    pos -= 1
            elif ch in (curses.KEY_DC, "\x04"):              # Delete / Ctrl-D
                del buf[pos:pos + 1]
            elif ch in (curses.KEY_LEFT, "\x02"):            # ← / Ctrl-B
                pos = max(pos - 1, 0)
            elif ch in (curses.KEY_RIGHT, "\x06"):           # → / Ctrl-F
                pos = min(pos + 1, len(buf))
            elif ch in (curses.KEY_HOME, "\x01"):
                pos = 0
            elif ch in (curses.KEY_END, "\x05"):
                pos = len(buf)
            elif ch == "\x15":                 # Ctrl-U
                kill = buf[:pos]
                del buf[:pos]
                pos = 0
            elif ch == "\x0b":                 # Ctrl-K
                kill = buf[pos:]
                del buf[pos:]
            elif ch == "\x19":                 # Ctrl-Y
                buf[pos:pos] = kill
                pos += len(kill)
            elif ch == "\x17":                 # Ctrl-W
                i = pos
                while i and buf[i - 1] == " ":
                    i -= 1
                while i and buf[i - 1] != " ":
                    i -= 1
                kill = buf[i:pos]
                del buf[i:pos]
                pos = i
            elif isinstance(ch, str) and ch.isprintable():
                buf.insert(pos, ch)
                pos += 1
    finally:
        try:
            curses.curs_set(0)
        except curses.error:
            pass

def menu(stdscr, items, cur=0):
    stdscr.timeout(-1)
    if not items:
        return None, 0
    cur, top = max(0, min(cur, len(items) - 1)), 0
    while True:
        h, _ = stdscr.getmaxyx()
        view = max(h - 1, 1)
        top = scroll(cur, top, view)
        stdscr.erase()
        for y, name in enumerate(items[top:top + view]):
            sel = top + y == cur
            add_line(stdscr, y, f"{'> ' if sel else '  '}{name}", ATTR_SEL if sel else 0)
        add_line(stdscr, h - 1, f"j/k выбор  l открыть  q выход   [{cur + 1}/{len(items)}]")
        stdscr.refresh()

        key = stdscr.getkey()
        new = navigate(key, cur, len(items), view)
        if new is not None:
            cur = new
        elif key in KEY_OPEN:
            return items[cur], cur
        elif key == "q":
            return None, cur

def draw_rows(stdscr, rows, top, view, cur, lo, hi, expanded, disks, sizes, devices,
              width=None, selected_paths=None):
    """Дерево слева, справа колонки: устройство, (дата при сортировке по времени) и размер.
    width — ширина области дерева (когда справа показывается превью)."""
    h, w = stdscr.getmaxyx()
    w = width or w
    visible = rows[top:top + view]
    tags = []
    for row in visible:
        devs = sorted({re.sub(r"^/dev/sd(?=[a-z][0-9]+$)", "", devices.get(d, "?"))
                       for d in disks.get(row[0], ())})
        tags.append(clean("[" + ", ".join(devs) + "]") if devs else "")

    size_width = 9
    date_width = 11 if SORT["mode"] != "name" else 0
    dev_width = min(max((len(t) for t in tags), default=0), 24, max(0, w // 4))
    size_col = w - size_width - 1
    date_col = size_col - date_width
    dev_col = date_col - dev_width - 2 if dev_width else date_col
    left_width = max(1, dev_col - 2)

    for y, (path, pre, nm, child) in enumerate(visible):
        if child is None:
            mark = "  "
        elif not child:
            mark = "· "                      # пустой каталог
        else:
            mark = "▾ " if path in expanded else "▸ "
        idx = top + y
        sel = idx == cur
        vis = lo is not None and lo <= idx <= hi
        marked = vis or path in (selected_paths or ())
        attr = ATTR_SEL if sel else (ATTR_VIS if marked else (ATTR_DIR if child else 0))
        left = f"{'>' if sel else ' '}{'*' if marked else ' '}{pre}{mark}{nm}"
        add_line(stdscr, y, clean(left)[:left_width], attr)
        if dev_width and tags[y]:
            add_line(stdscr, y, tags[y][:dev_width], attr, dev_col)
        if date_width:
            add_line(stdscr, y, f"{fmt_date(path):>10}", attr, date_col)
        add_line(stdscr, y, f"{human(sizes.get(path, 0)):>{size_width}}"[-size_width:],
                 attr, size_col)

# ---------- сохранение положения в дереве ----------
