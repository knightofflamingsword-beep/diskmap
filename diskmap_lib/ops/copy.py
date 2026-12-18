"""Копирование файлов и каталогов на локальную машину."""
from ..common import *
from ..dialogs import confirm_lines, prompt_edit
from .transfer import *

KEY_COPY = ("c",)

def nearest_existing(path):
    """Ближайший существующий предок (для замера свободного места)."""
    while path and not os.path.exists(path):
        parent = os.path.dirname(path)
        if parent == path:
            break
        path = parent
    return path or "/"

def remote_has_rsync():
    """True/False; RuntimeError — сбой транспорта."""
    out = run("command -v rsync >/dev/null 2>&1 && echo OK || echo NO")
    return "OK" in out.split()

def copy_target_inside_source(source, dest):
    """True, если локальное назначение равно источнику или находится внутри него.

    realpath нужен, чтобы обнаруживать обход проверки через символьную ссылку
    или через симлинк в одном из родительских каталогов назначения.
    """
    source_real = os.path.realpath(source)
    dest_real = os.path.realpath(dest)
    try:
        return os.path.commonpath((source_real, dest_real)) == source_real
    except ValueError:                         # например, разные диски/тома
        return False

def start_copy(plan, dest, total):
    """plan: [(путь, диск, источник, это_папка)]. Копирует в фоне: по одному запуску rsync
    на диск. Прогресс — в JOBS (статус-бар), итог — в NOTES. Возвращает '' или ошибку."""
    conflict = type_conflict_message(
        (path for path, _disk, _src, _is_dir in plan), "копирование"
    )
    if conflict:
        return conflict
    if deleting_now():
        return "идёт удаление — копирование недоступно (x — остановить)"
    option_error = copy_option_error()
    if option_error:
        return f"копирование: {option_error}"
    source_specs = [(src, disk, is_dir) for _path, disk, src, is_dir in plan]
    source_error = verify_sources_mounted(source_specs)
    if source_error:
        return f"копирование: {source_error}"
    if not SSH_HOST:
        for _path, _disk, src, _is_dir in plan:
            if copy_target_inside_source(src, dest):
                return "нельзя копировать папку в саму себя"
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as e:
        return f"{dest}: {e}"
    runs = {}
    for _, disk, src, _ in plan:
        runs.setdefault(disk, []).append(src)
    uniq = list(dict.fromkeys(p for p, _, _, _ in plan))
    # При неизвестном размере не выводим % из rsync: progress2 учитывает и файлы,
    # пропущенные --ignore-existing, поэтому такой процент может никогда не достичь 100.

    job = {"name": uniq[0][-1] if len(uniq) == 1 else f"{len(uniq)} объектов", "cur": "",
           "done": 0, "total": total, "t0": time.monotonic(), "state": "run",
           "cancel": False, "src": None, "proc": None, "phase": "get", "kind": "copy"}
    JOBS[:] = [j for j in JOBS if j["state"] == "run"]
    JOBS.append(job)

    def handle(line, base):
        """Строка вывода rsync → обновляет job. Возвращает байты текущего запуска или None."""
        if not line:
            return None
        m = PROG_RE.match(line)
        if m:
            cur = int(m.group(1).replace(",", ""))
            job["done"] = base + cur
            return cur
        if not is_rsync_status_line(line):
            job["cur"] = os.path.basename(line.rstrip("/")) or line
        return None

    def pump(proc, base):
        """Читает вывод rsync до конца. Возвращает последнее значение «передано»."""
        last, buf = 0, b""
        try:
            while True:
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    break
                buf += chunk
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                for raw in parts:
                    got = handle(raw.decode("utf-8", "replace").strip(), base)
                    if got is not None:
                        last = got
        except OSError:
            pass
        if buf:
            got = handle(buf.decode("utf-8", "replace").strip(), base)
            if got is not None:
                last = got
        try:
            proc.stdout.close()
        except OSError:
            pass
        return last

    def worker():
        errs, base, cancelled, warned = [], 0, False, False
        for disk, sources in runs.items():
            if job["cancel"]:
                cancelled = True
                break
            errf, errpath = temp_log("log-")
            try:
                proc = subprocess.Popen(copy_argv(sources, dest), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=errf,
                                        start_new_session=True)
            except (OSError, ValueError) as e:
                if errpath:
                    _unlink(errpath)
                errs.append(f"[{disk}]: не удалось запустить: {e}")
                continue
            finally:
                if errf is not subprocess.DEVNULL:
                    errf.close()
            job["proc"] = proc
            if job["cancel"]:                  # отмену нажали, пока процесс запускался
                _signal(proc, signal.SIGTERM)
            base += pump(proc, base)
            rc = proc.wait()
            err = _error_line(errpath) if errpath else ""
            if errpath:
                _unlink(errpath)
            if job["cancel"]:
                cancelled = True
                break
            if rc == 24:                       # файл исчез во время копирования
                warned = True
            elif rc:
                errs.append(f"[{disk}]: rsync код {rc}" + (f" — {err}" if err else ""))
        if cancelled:
            note = (f"■ копирование отменено (в {dest} может лежать недокачанное "
                    f"в {PARTIAL_DIR}; повторный запуск продолжит)")
        elif errs:
            note = ("копирование: " + "; ".join(errs[:2])
                    + (f"; …ещё {len(errs) - 2}" if len(errs) > 2 else "")
                    + "; повторный запуск докачает")
        elif warned:
            note = f"✔ скопировано в {dest} (часть файлов исчезла во время копирования)"
        else:
            note = f"✔ скопировано в {dest}"
        NOTES.append(note)                    # сначала сообщение, потом снимаем статус
        job["state"] = "done"

    threading.Thread(target=worker, daemon=True).start()
    return ""

def copy_items(stdscr, tree, disks, sizes, paths):
    """c: спрашивает локальную папку, проверяет, показывает подтверждение и копирует в фоне.
    Файл берётся с одного диска, папка — со всех (содержимое сливается без перезаписи)."""
    if copying_now():
        return "копирование уже идёт — x остановит его"
    if moving_now():
        return "идёт перемещение — копирование недоступно (x — остановить)"
    if deleting_now():
        return "идёт удаление — копирование недоступно (x — остановить)"
    option_error = copy_option_error()
    if option_error:
        return f"копирование: {option_error}"
    if not paths:
        return "нечего копировать"
    conflict = type_conflict_message(paths, "копирование")
    if conflict:
        return conflict
    if not shutil.which("rsync"):
        return "на этом ПК не найден rsync"
    chosen = set(paths)
    top = [p for p in dict.fromkeys(paths)                 # вложенные строки не нужны
           if not any(p[:i] in chosen for i in range(1, len(p)))]

    text = prompt_edit(stdscr, "Копировать в: ", EXTRACT_DEFAULT)
    if not text:
        return "копирование отменено"
    dest = os.path.abspath(os.path.expanduser(text))
    if has_ctl(dest):
        return "в пути назначения табы или переводы строк"

    plan, errs = [], []
    for p in top:
        ds = disks.get(p)
        if not ds:
            errs.append(f"{p[-1]}: не найден диск")
            continue
        is_dir = isinstance(node_at(tree, p), dict)
        for disk in (sorted(ds) if is_dir else [min(ds)]):
            src = full_path(p, disk)
            if has_ctl(src):
                errs.append(f"{p[-1]} [{disk}]: в пути табы или переводы строк")
            elif not SSH_HOST and copy_target_inside_source(src, dest):
                errs.append(f"{p[-1]}: нельзя копировать папку в саму себя")
            else:
                plan.append((p, disk, src, is_dir))
    names = [p[-1] for p in top]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        errs.append(f"{', '.join(dup[:3])}: одинаковые имена в разных папках")
    if errs:
        return "; ".join(errs[:3]) + (f"; …ещё {len(errs) - 3}" if len(errs) > 3 else "")

    if SSH_HOST:
        try:
            if not remote_has_rsync():
                return "на сервере не найден rsync"
        except RuntimeError as e:
            return f"копирование: {e}"
    try:
        free = shutil.disk_usage(nearest_existing(dest)).free
    except OSError as e:
        return f"{dest}: {e}"

    multi = any(is_dir and len(disks.get(p, ())) > 1 for p, _, _, is_dir in plan)
    total = sum(sizes.get(p, 0) for p in top)
    # Свободное место могло уменьшиться из-за .rsync-partial после прерванного
    # запуска. Полная оценка тогда завышает остаток, поэтому не блокируем докачку:
    # показываем предупреждение и оставляем окончательное решение пользователю.
    multi_source = any(len(disks.get(p, ())) > 1 for p in top)
    approx = "≤" if multi_source else ""
    lines = [f"→ {dest}   (свободно {human(free)})"]
    if not os.path.isdir(dest):
        lines.append("⚠ папки назначения нет — будет создана")
    if total > free:
        lines.append(f"⚠ места может не хватить: до {human(total)}")
    clash = [p[-1] for p in top if os.path.lexists(os.path.join(dest, p[-1]))]
    if clash:
        lines.append("⚠ уже есть в папке, существующие файлы не трогаем: "
                     + ", ".join(clash[:5]) + ("…" if len(clash) > 5 else ""))
    if multi:
        lines.append("ℹ папка есть на нескольких дисках — копируем со всех, одинаковое пропускается")
    for p in top:
        is_dir = isinstance(node_at(tree, p), dict)
        selected_disks = sorted({d for q, d, _, _ in plan if q == p})
        ds = ", ".join(selected_disks)
        mark = "≤" if len(disks.get(p, ())) > 1 else " "
        lines.append(f"  {p[-1]}{'/' if is_dir else ''}  [{ds}]  {mark}{human(sizes.get(p, 0))}")
        if not is_dir and len(disks.get(p, ())) > 1:
            lines.append(f"    ℹ копии есть на {', '.join(sorted(disks[p]))}; берём только с {ds}")
    if not confirm_lines(stdscr, lines,
                         f"Скопировать {len(top)} ({approx}{human(total)})? "
                         "y — да, любая другая — отмена"):
        return "копирование отменено"
    # При коллизиях progress2 включает размеры уже существующих файлов в знаменатель.
    # Поэтому показываем байты и неопределённый индикатор, а не ложный процент.
    progress_total = 0 if multi_source or clash else total
    return start_copy(plan, dest, progress_total)

# ---------- удаление выбранных объектов ----------
