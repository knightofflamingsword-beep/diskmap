"""Главный цикл curses-приложения и сохранение состояния браузера."""
from .common import *
from .media import *
from .archives import *
from .tree import *
from .dialogs import *
from .operations import *

def browse_timeout(preview=False, extracting=False, playing=False, sticky_until=None, now=None):
    """Таймаут curses до следующего обновления; нужен в том числе для сгорания sticky."""
    waits = []
    if preview:
        waits.append(100)
    if extracting:
        waits.append(200)
    if playing:
        waits.append(400)
    if sticky_until is not None:
        now = time.monotonic() if now is None else now
        remaining = max(1, int((sticky_until - now) * 1000))
        waits.append(min(remaining, 1000))
    return min(waits) if waits else -1

def state_path():
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state")
    return os.path.join(base, "diskmap", "state.json")

def load_state():
    try:
        with open(state_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}

def save_state(key, value):
    data = load_state()
    data[key] = value
    path = state_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except (OSError, ValueError):
        pass

def selection_commit(selected, paths):
    """Добавляет диапазон путей к накопленному выделению."""
    selected.update(paths)
    return len(selected)


def selection_ordered(order, selected):
    """Выбранные пути в стабильном порядке дерева."""
    return [path for path in order if path in selected]


def selection_toggle(selected, path):
    """Переключает отметку одного элемента. Возвращает True, если элемент отмечён."""
    if path in selected:
        selected.remove(path)
        return False
    selected.add(path)
    return True


def quit_warning(jobs):
    """Предупреждение о фоновых задачах; [] означает, что выход безопасен."""
    running = [job for job in jobs if job.get("state") == "run"]
    if not running:
        return []
    names = ", ".join(clean(job.get("name") or job.get("kind") or "?")
                      for job in running)
    return [
        f"⚠ активные фоновые задачи: {names}",
        "при выходе наблюдатели завершатся — итог и журналы могут не сохраниться",
        "дождись завершения или вернись в браузер и нажми x для остановки",
    ]


def confirm_quit(stdscr, jobs):
    """Подтверждает выход, если остались фоновые задачи."""
    warning = quit_warning(jobs)
    if not warning:
        return True
    return confirm_lines(
        stdscr, warning,
        "Выйти, не дожидаясь задач? y — выйти, любая другая — остаться",
    )


def stop_action(stdscr):
    """Сначала останавливает плеер; фоновые задачи — только после подтверждения."""
    stopped = stop_playback()
    running = [job for job in JOBS if job.get("state") == "run"]
    if stopped:
        if running:
            return "■ плеер остановлен; x ещё раз — остановить фоновые задачи"
        return "■ плеер остановлен"
    if not running:
        return "нечего останавливать"

    names = ", ".join(
        clean(job.get("name") or job.get("kind") or "?") for job in running
    )
    warning = [
        f"⚠ активные фоновые задачи: {names}",
        "при остановке часть файлов уже могла быть передана или удалена",
    ]
    if not confirm_lines(
        stdscr, warning,
        "Остановить фоновые задачи? y — остановить, любая другая клавиша — отмена",
    ):
        return "остановка фоновых задач отменена"

    cancelled = cancel_jobs()
    return "■ останавливаю фоновые задачи…" if cancelled else "нечего останавливать"


def rename_block_reason():
    """Почему сейчас нельзя переименовывать (None — можно)."""
    if moving_now():
        return "идёт перемещение — переименовать можно после него (x — остановить)"
    if copying_now():
        return "идёт копирование — переименовать можно после него (x — остановить)"
    if deleting_now():
        return "идёт удаление — переименовать можно после него (x — остановить)"
    return None


def browse(stdscr, tree, disks, sizes, devices, name, known_disks=None):
    """'back' — меню, 'rescan' — перечитать дерево, None — выход.
    Раскрытые папки и курсор запоминаются на диск при любом выходе (в т.ч. при r)."""
    key = f"{SSH_HOST}:{name}"
    st = {}
    try:
        return _browse(stdscr, tree, disks, sizes, devices, load_state().get(key, {}), st,
                       known_disks=known_disks)
    finally:
        if "cur" in st:
            save_state(key, {"cur": list(st["cur"]),
                             "open": sorted(list(p) for p in st["open"])})

def _browse(stdscr, tree, disks, sizes, devices, saved, st, known_disks=None):
    known_disks = set(get_mounted_disks()) if known_disks is None else set(known_disks)
    order = list(all_paths(tree))
    pos = {p: i for i, p in enumerate(order)}
    root_open = {(k,) for k in tree}
    expanded, cur, top = set(root_open), 0, 0

    # восстанавливаем раскрытые папки и позицию курсора
    if "open" in saved:
        expanded = set()
        for p in saved["open"]:
            try:
                p = tuple(p)
                if p and isinstance(node_at(tree, p), dict):
                    expanded.add(p)
            except (KeyError, TypeError):
                pass
    want = tuple(saved.get("cur", ()))
    idx = {r[0]: i for i, r in enumerate(flatten(tree, expanded))}
    cur = 0
    for n in range(len(want), 0, -1):          # файла нет (перемещён) — ближайший родитель
        if want[:n] in idx:
            cur = idx[want[:n]]
            break
    top = max(0, cur - stdscr.getmaxyx()[0] // 2)

    query, matches, ok, msg = "", [], None, take_notes()
    anchor = None                                  # активный диапазон выделения
    selected = set()                               # накопленные отмеченные пути
    sticky = None                                  # (текст, до когда) — сообщение в футере

    def commit_range():
        """Сохраняет текущий диапазон в общий набор отметок и выходит из режима."""
        nonlocal anchor
        if anchor is not None and lo is not None:
            selection_commit(selected, (row[0] for row in rows[lo:hi + 1]))
        anchor = None

    def action_paths():
        """Отмеченные пути плюс незавершённый диапазон; при вызове диапазон сохраняется."""
        commit_range()
        return selection_ordered(order, selected)

    def rows_for_paths(paths):
        """Строки дерева для отмеченных путей, даже если фильтр сейчас их скрывает."""
        result = []
        for p in paths:
            try:
                child = node_at(tree, p)
            except (KeyError, TypeError):
                continue
            result.append((p, "", p[-1], child))
        return result


    def remapped(changes):
        """После переименований: переносим раскрытые ветки и пересчитываем фильтр."""
        nonlocal order, pos, matches, ok, expanded, query, selected
        expanded = rekey_paths_many(expanded, changes)
        selected = rekey_paths_many(selected, changes)
        order = list(all_paths(tree))
        pos = {p: i for i, p in enumerate(order)}
        if query:
            words = query.lower().split()
            matches = [p for p in order if all(wd in p[-1].lower() for wd in words)]
            if matches:
                ok, anc = make_filter(matches)
                expanded |= anc
            else:                                  # совпадений не осталось — снимаем фильтр
                query, matches, ok = "", [], None

    while True:
        rows = flatten(tree, expanded, ok)
        if not rows:
            return "back"
        cur = max(0, min(cur, len(rows) - 1))
        h, w = stdscr.getmaxyx()
        view = max(h - 1, 1)
        top = scroll(cur, top, view)

        lo = hi = None
        if anchor is not None:
            ai = next((i for i, r in enumerate(rows) if r[0] == anchor), cur)
            lo, hi = min(ai, cur), max(ai, cur)

        stdscr.erase()
        draw_rows(stdscr, rows, top, view, cur, lo, hi, expanded, disks, sizes, devices,
                  int(w * PREVIEW_FRAC) if PV.on else None, selected_paths=selected)

        footer = ("l откр  v диапазон  Space отметка  u снять всё  R имя  B массово  "
                  "! shell  a архив  m перем  c копир  d удал  p путь  s сорт  e извлечь  "
                  "i превью  h назад  x стоп  r обнов  / фильтр  q выход")
        if query:
            footer = f"фильтр: {query} [{len(matches)}]  n/N дальше/назад  Esc сбросить  q выход"
        if anchor is not None:
            range_count = len(rows[lo:hi + 1])
            footer = (f"ДИАПАЗОН: {range_count}  отмечено: {len(selected)}  "
                      "v добавить  Esc отмена  a архив  m перем  c копир  d удал  p пути")
        elif selected:
            footer = (f"ОТМЕЧЕНО: {len(selected)}  v ещё диапазон  Space снять/добавить  "
                      "u снять всё  a архив  m перем  c копир  d удал  p пути  l открыть")
        if query and selected and anchor is None:
            footer += f"  отмечено: {len(selected)}"
        if not msg:
            msg = take_notes()                   # сюда же попадают ошибки mpv из фона
        if msg:
            sticky, msg = (msg, time.monotonic() + 5), ""
        if sticky and time.monotonic() >= sticky[1]:
            sticky = None                        # сообщение протухло по времени
        status = extract_status(w)               # статус-бар распаковки
        if status:
            footer = status                      # прогресс важнее подтверждения
        elif sticky:
            footer = sticky[0]
        add_line(stdscr, h - 1, footer)
        stdscr.refresh()

        path, _, _, child = rows[cur]
        st["cur"], st["open"] = path, set(expanded)   # для сохранения положения
        disk = first_disk(disks, path)
        target = None

        # превью: одиночная картинка (до PREVIEW_MAX) или видео (теперь работает и в визуальном режиме)
        e_ = ext(path[-1])
        if (PV.on and child is None and disk
                and (e_ in VIDEO_EXT
                     or (e_ in IMAGE_EXT and sizes.get(path, 0) <= PREVIEW_MAX))):
            PV.request(
                (full_path(path, disk), path[-1]),
                (sizes.get(path, 0), TIMES.get(path, (0, 0))[0]),
            )
        else:
            PV.request(None)
        PV.tick(w, h)

        # Просыпаемся для превью/фоновых задач и для истечения сообщения,
        # даже если пользователь не нажимает клавиши.
        stdscr.timeout(browse_timeout(
            preview=PV.pending(), extracting=extracting_now(), playing=playing_now(),
            sticky_until=sticky[1] if sticky else None))
        if AUTO_RESCAN:                          # перемещение закончилось — обновляем дерево
            while AUTO_RESCAN:                   # pop, а не extend+clear: без потери записей
                NOTES.append(AUTO_RESCAN.pop(0))
            return "rescan"
        try:
            key = stdscr.getkey()
        except curses.error:
            continue
        sticky = None                            # любая клавиша убирает сообщение

        if key == "KEY_RESIZE":
            PV.hide()                            # координаты изменились — перерисуем
            continue
        if key == "i":
            msg = PV.toggle()
            continue

        # ---------- общее для обоих режимов ----------
        new = navigate(key, cur, len(rows), view)
        if new is not None:
            cur = new
            continue
        if key == "x":
            msg = stop_action(stdscr)
            continue
        if key in KEY_VIS:
            if anchor is None:
                anchor = path
                msg = "выделение: j/k или стрелки, v — добавить диапазон"
            else:
                commit_range()
                msg = f"добавлено в выделение: {len(selected)}"
            continue
        if key == "\x1b" and anchor is not None:
            anchor = None
            msg = "текущий диапазон отменён" if selected else ""
            continue
        if key == " " and anchor is None:
            marked = selection_toggle(selected, path)
            msg = f"{'отмечено' if marked else 'снята отметка'}: {path[-1]}"
            continue
        if key in ("u", "U") and anchor is None:
            count = len(selected)
            selected.clear()
            msg = f"сняты все отметки: {count}" if count else "нет отмеченных элементов"
            continue

        if archiving_now() and (key in KEY_OPEN or key in KEY_DELETE or key in KEY_MOVE
                                or key in KEY_BULK or key in KEY_RENAME
                                or key in ("!", "a")):
            msg = "идёт создание архива — не изменяй исходники до завершения (x — остановить)"
            continue
        if key == "a":
            paths = action_paths() or [path]
            conflict = archive_multidisk_conflict(paths, disks)
            if conflict:
                msg = (f"{conflict[-1]}: объект есть на нескольких дисках — "
                       "архивирование отменено, чтобы архив не был неполным")
                continue
            picked = [(p, first_disk(disks, p)) for p in paths]
            msg = archive_items(stdscr, tree, picked)
            continue
        if key == "p" and (anchor is not None or selected):
            paths = action_paths()
            picked = [(p, first_disk(disks, p)) for p in paths]
            msg = copy_paths(picked)
            continue
        if key in KEY_OPEN and (anchor is not None or selected):
            paths = action_paths()
            selected_rows = rows_for_paths(paths)
            picked = pick(selected_rows, 0, len(selected_rows) - 1, disks) if selected_rows else []
            msg = open_picked(stdscr, picked) if picked else "в выделении нет файлов"
            continue
        if key == "!":
            commit_range()
            directory_path = path if child is not None else path[:-1]
            if not disk:
                msg = f"{path[-1]}: не найден диск"
            elif not directory_path:
                msg = "не удалось определить выбранный каталог"
            else:
                msg = open_shell(stdscr, full_path(directory_path, disk))
            continue
        if key in KEY_BULK or key in KEY_RENAME:
            reason = rename_block_reason()
            if reason:
                msg = reason
                continue
        if key in KEY_DELETE:
            picked = action_paths() or [path]
            msg = delete_items(stdscr, tree, disks, sizes, picked)
            continue
        if key in KEY_MOVE:
            picked = action_paths() or [path]
            msg = move_items(stdscr, tree, disks, sizes, picked, known_disks=known_disks)
            continue
        if key in KEY_COPY:
            picked = action_paths() or [path]
            msg = copy_items(stdscr, tree, disks, sizes, picked)
            continue
        if key in KEY_BULK:
            picked = action_paths()
            if not picked:
                picked = bulk_targets(tree, path, child, ok)
            msg, state, changed = bulk_rename(stdscr, tree, disks, sizes, picked)
            if state == "rescan":
                NOTES.append(msg)                # сообщение переживёт пересканирование
                return "rescan"
            if state == "ok":
                anchor = None                    # переименовано — снимаем выделение
                remapped(changed)
                target = dict(changed).get(path, path)
        if key in ("s", "S"):
            # s — следующий режим сортировки, S — направление
            if key == "s":
                SORT["mode"] = SORT_MODES[(SORT_MODES.index(SORT["mode"]) + 1) % len(SORT_MODES)]
            else:
                SORT["rev"] = not SORT["rev"]
            save_state(SORT_KEY, dict(SORT))
            order = list(all_paths(tree))
            pos = {p: i for i, p in enumerate(order)}
            if query:
                words = query.lower().split()
                matches = [p for p in order if all(wd in p[-1].lower() for wd in words)]
            rows = flatten(tree, expanded, ok)
            cur = next((i for i, r in enumerate(rows) if r[0] == path), cur)   # курсор остаётся на своём файле
            msg = sort_label()
            continue
        if key == "q":
            if not confirm_quit(stdscr, JOBS):
                continue
            return None

        # В режиме диапазона доступны навигация, фиксация/отмена и операции выше.
        if anchor is not None:
            continue

        # ---------- обычный режим ----------
        if key == "p":
            picked = action_paths() or [path]
            items = [(p, first_disk(disks, p)) for p in picked]
            msg = copy_paths(items) if all(d for _, d in items) else f"{path[-1]}: не найден диск"
        elif key in KEY_RENAME:
            if not disk:
                msg = f"{path[-1]}: не найден диск"
            elif len(path) == 1:               # верхняя папка — пункт меню, её имя нужно другим скриптам
                msg = TOP_MSG
            else:
                new = prompt_edit(stdscr, "Новое имя: ", path[-1])
                if new is None:
                    msg = "переименование отменено"
                else:
                    msg, state, changed = rename_one(tree, disks, sizes, path, new)
                    if state == "rescan":
                        NOTES.append(msg)      # сообщение переживёт пересканирование
                        return "rescan"
                    if state == "ok":
                        remapped(changed)
                        target = changed[0][1]
        elif key == "e":
            if child is not None or not disk:
                msg = "выбери файл-архив"
            else:
                remote = full_path(path, disk)
                try:
                    kind = archive_kind(remote)
                except RuntimeError as e:
                    msg = f"{path[-1]}: {e}"
                    continue
                if not kind:
                    msg = take_notes() or f"{path[-1]}: не похоже на архив (tar, zip, rar, 7z)"
                else:
                    dest = prompt_edit(
                        stdscr, "Распаковать в (Esc — отмена): ",
                        os.path.expanduser(EXTRACT_DEFAULT),
                    )
                    if not dest:
                        msg = "распаковка отменена"
                    else:
                        msg = extract(remote, path[-1], kind, dest, sizes.get(path, 0))
        elif key in KEY_OPEN and child is None:
            msg = open_picked(stdscr, [(path, disk)]) if disk else f"{path[-1]}: не найден диск"
        elif key in KEY_OPEN:
            if path not in expanded:
                expanded.add(path)
            elif child:
                cur = min(cur + 1, len(rows) - 1)
        elif key in KEY_BACK:
            if len(path) == 1:
                return "back"
            if path in expanded:
                expanded.discard(path)
            else:
                cur = next((i for i, r in enumerate(rows) if r[0] == path[:-1]), cur)
        elif key == "r":
            return "rescan"
        elif key == "/" or (key == "\x1b" and query):
            q = prompt(stdscr, "/") if key == "/" else ""
            if not q:
                query, matches, ok, expanded = "", [], None, set(root_open)
                target = path
            else:
                # каждое слово запроса должно входить в имя (без учёта регистра)
                words = q.lower().split()
                found = [p for p in order if all(wd in p[-1].lower() for wd in words)]
                if found:
                    query, matches = q, found
                    ok, anc = make_filter(matches)
                    expanded = set(root_open) | anc   # сразу показываем совпадения
                    cur, top = 0, 0
                    target = found[0]
                else:
                    msg = f"«{q}»: ничего не найдено"
        elif key in ("n", "N") and matches:
            target = next_match(matches, pos, path, 1 if key == "n" else -1)

        if target:
            for i in range(1, len(target)):
                expanded.add(target[:i])
            rows = flatten(tree, expanded, ok)
            cur = next((i for i, r in enumerate(rows) if r[0] == target), cur)

def app(stdscr, items):
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    stdscr.keypad(True)
    init_colors(stdscr)
    s = load_state().get(SORT_KEY, {})            # сохранённая сортировка
    if isinstance(s, dict) and s.get("mode") in SORT_MODES:
        SORT["mode"], SORT["rev"] = s["mode"], bool(s.get("rev"))
    try:
        prune_cache(cache_dir())
    except (OSError, RuntimeError):
        pass
    mkey = f"{SSH_HOST}:__menu__"                  # запомненная папка в главном меню
    last = load_state().get(mkey)
    cur = items.index(last) if last in items else 0
    while True:
        name, cur = menu(stdscr, items, cur)
        if not name:
            if confirm_quit(stdscr, JOBS):
                return
            continue
        save_state(mkey, name)
        while True:
            while AUTO_RESCAN:                   # итог перемещения, пока были в меню
                NOTES.append(AUTO_RESCAN.pop(0))
            show_message(stdscr, "Сканирую...")
            try:
                mounted_disks = get_mounted_disks()
                tree, disks, sizes, devices = build_tree([name])
            except RuntimeError as e:
                show_error(stdscr, e)
                break
            if not tree:
                show_error(stdscr, f"{name}: пусто или недоступно")
                break
            res = browse(stdscr, tree, disks, sizes, devices, name,
                         known_disks=mounted_disks)
            PV.reset()                           # уходим из дерева — убираем картинку
            if res == "rescan":
                continue
            if res != "back":
                return
            break

def main():
    where = SSH_HOST or "локально"
    try:
        items = get_items()
    except RuntimeError as e:
        print(f"Не удалось выполнить команду ({where}): {e}", file=sys.stderr)
        sys.exit(1)
    if not items:
        print("Ничего не найдено")
        return
    try:
        curses.wrapper(app, items)
    except KeyboardInterrupt:
        pass
    finally:
        PV.close()
