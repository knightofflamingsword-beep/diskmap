"""Перемещение объектов между каталогами и файловыми системами."""
from ..common import *
from ..dialogs import confirm_lines, prompt_edit
from . import transfer
from .transfer import *
from ..operation_log import append_move_log

def _destination_mountpoint(dest):
    """Корень диска назначения, если путь лежит непосредственно под MOUNT."""
    prefix = MOUNT + "/"
    if not dest.startswith(prefix):
        return None
    disk = dest[len(prefix):].split("/", 1)[0]
    return posixpath.join(MOUNT, disk) if disk else None


def move_preflight(dest, names):
    """Проверка на сервере до запуска: есть ли rsync, папка назначения, свободное место
    и какие из names там уже есть (индексы). RuntimeError — сбой транспорта."""
    q = shlex.quote
    disk_root = _destination_mountpoint(dest)
    if not disk_root:
        raise RuntimeError(f"назначение должно быть внутри {MOUNT}/")
    lines = [destination_guard_function(),
             f"if mountpoint -q -- {q(disk_root)}; then echo MOUNTED; else echo NOTMOUNTED; fi",
             f"d={q(dest)}",
             f'if guard_destination {q(disk_root)} "$d" 1; then echo PATHOK; else echo BADPATH; fi',
             "command -v rsync >/dev/null 2>&1 || echo NORSYNC",
             "p=$d",
             'while [ ! -d "$p" ] && [ "$p" != / ]; do p=$(dirname -- "$p"); done',
             'if [ -d "$d" ]; then echo DIR; else echo NODIR; fi',
             'df -Pk -- "$p" 2>/dev/null | awk \'NR==2 {print "FREE " $4}\'']
    for i, name in enumerate(names):
        t = f'"$d"/{q(name)}'
        lines.append(f'if [ -e {t} ] || [ -L {t} ]; then echo "EXISTS {i}"; fi')
    info = {"rsync": True, "dir": False, "free": None, "exists": [], "path_ok": False}
    mounted = False
    for line in run("\n".join(lines)).splitlines():
        if line == "MOUNTED":
            mounted = True
        elif line == "NOTMOUNTED":
            mounted = False
        elif line == "NORSYNC":
            info["rsync"] = False
        elif line == "DIR":
            info["dir"] = True
        elif line == "BADPATH":
            raise RuntimeError("путь назначения через симлинк выходит за пределы диска")
        elif line == "PATHOK":
            info["path_ok"] = True
        elif line.startswith("FREE "):
            try:
                info["free"] = int(line[5:]) * 1024
            except ValueError:
                pass
        elif line.startswith("EXISTS "):
            try:
                info["exists"].append(int(line[7:]))
            except ValueError:
                pass
    if not mounted:
        disk = posixpath.basename(disk_root)
        raise RuntimeError(f"диск назначения «{disk}» не смонтирован")
    if not info["path_ok"]:
        raise RuntimeError("не удалось подтвердить реальный путь назначения")
    return info

def move_script(srcs, dirs, dest, create):
    """sh-скрипт для сервера. Быстрый путь: если объект на той же файловой системе, что и
    назначение, и такого имени там нет — `mv -nT` (без перезаписи, с точной трактовкой цели).
    Всё остальное — rsync с удалением источника после успешной передачи;
    затем (только при коде 0) подсчёт оставшегося и удаление пустых папок-источников.
    --ignore-existing: ничего в назначении не перезаписываем; такие файлы остаются в источнике."""
    q = shlex.quote
    opts = " ".join(q(o) for o in transfer.RSYNC_OPTS)
    dq = q(dest.rstrip("/") + "/")
    lines = []
    disk_root = _destination_mountpoint(dest)
    if disk_root:
        lines.extend([
            f"mountpoint -q -- {q(disk_root)} || "
            "{ echo 'destination disk is not mounted' >&2; exit 98; }",
            destination_guard_function(),
            f"guard_destination {q(disk_root)} {q(dest)} 1 || "
            "{ echo 'destination is outside the disk or crosses a nested mount' >&2; exit 98; }",
            f"dest_real=$(realpath -m -- {q(dest)} 2>/dev/null) || "
            "{ echo 'cannot resolve destination path' >&2; exit 98; }",
        ])
    # Check source mounts again in the command that actually performs the move.
    source_specs = []
    mount_prefix = (MOUNT or "/").rstrip("/") + "/"
    dir_set = set(dirs)
    for src in srcs:
        if src.startswith(mount_prefix):
            disk = src[len(mount_prefix):].split("/", 1)[0]
            if disk:
                source_specs.append((src, disk, src in dir_set))
    if source_specs:
        lines.extend(source_guard_lines(source_specs))
    # A textual destination can be a symlink into the selected source directory.
    for directory in dirs:
        quoted_directory = q(directory)
        lines.extend([
            f"if [ -e {quoted_directory} ] || [ -L {quoted_directory} ]; then",
            f'source_parent=$(realpath -e -- "$(dirname -- {quoted_directory})" 2>/dev/null) || '
            "{ echo 'cannot resolve selected source directory' >&2; exit 98; }",
            f'source_real="$source_parent/$(basename -- {quoted_directory})"',
            'case "$dest_real" in',
            '    "$source_real"|"$source_real"/*) '
            "echo 'destination is inside selected source' >&2; exit 98 ;;",
            'esac',
            "fi",
        ])
    if create:
        lines.append(f"mkdir -p -- {q(dest)} || exit 99")
    lines += [
        f"dd=$(stat -c %d -- {q(dest)} 2>/dev/null)",
        "fast=0",
        # Проверяем результат mv -nT по inode: код 0 не гарантирует перенос.
        "move_noclobber() {",
        "    from=$1; to=$2",
        '    [ -e "$from" ] || [ -L "$from" ] || return 1',
        "    before=$(stat -c %d:%i -- \"$from\" 2>/dev/null) || return 1",
        '    [ -n "$before" ] || return 1',
        '    mv -nT -- "$from" "$to" || return 1',
        '    [ ! -e "$from" ] && [ ! -L "$from" ] || return 1',
        "    after=$(stat -c %d:%i -- \"$to\" 2>/dev/null) || return 1",
        '    [ "$before" = "$after" ]',
        "}",
        "set --",
    ]
    for index, src in enumerate(srcs):
        lines.append(f's={q(src)}; t={dq}"$(basename -- "$s")"; '
                     'sd=$(stat -c %d -- "$s" 2>/dev/null)')
        lines.append('if [ -n "$dd" ] && [ "$sd" = "$dd" ] && [ ! -e "$t" ] && [ ! -L "$t" ] '
                     '&& move_noclobber "$s" "$t"; then '
                     f'fast=$((fast+1)); printf \'{MOVE_FAST_ITEM}{index}\\n\'; '
                     f'else set -- "$@" "$s"; printf \'{MOVE_RSYNC_SOURCE}{index}\\n\'; fi')
    lines += [
        f"printf '{MOVE_FAST}%s\\n' \"$fast\"",
        "rc=0",
        'if [ "$#" -gt 0 ]; then',
        "    rsync " + opts + " --one-file-system --no-inc-recursive --info=progress2,name1 --outbuf=N "
        f"--out-format={q(MOVE_RSYNC_ITEM + '%i|%n%L')} "
        f"--remove-source-files --ignore-existing --partial-dir={PARTIAL_DIR} "
        f'-- "$@" {dq}',
        "    rc=$?",
        "fi",
        'if [ "$rc" -eq 0 ]; then',
        "    left=0",
        "    find_failed=0",
        "    count_file=$(mktemp) || find_failed=1",
        '    if [ "$find_failed" -eq 0 ]; then',
        '        for s do',
        '            if [ -e "$s" ] || [ -L "$s" ]; then',
        '                if ! find "$s" -xdev ! -type d -printf x >> "$count_file"; then find_failed=1; fi',
        '            fi',
        '        done',
        '        left=$(wc -c < "$count_file") || find_failed=1',
        '        rm -f -- "$count_file"',
        '    fi',
        f"    printf '{MOVE_LEFT}%s\\n' \"$left\"",
    ]
    if dirs:
        lines.append('    if [ "$find_failed" -eq 0 ]; then')
        for directory in dirs:
            quoted = q(directory)
            lines.append(
                f"        if [ -d {quoted} ]; then "
                f"find {quoted} -xdev -depth -type d -empty -delete; fi"
            )
        lines.append("    fi")
    lines += [
        '    if [ "$find_failed" -ne 0 ]; then',
        '        printf "could not inspect remaining source files\\n" >&2',
        '        rc=1',
        '    fi',
        "fi",
        'exit "$rc"',
    ]
    return "\n".join(lines)

def start_move(plan, dest, create, total):
    """plan: [(путь, диск, источник, это_папка)]. Запускает rsync в фоне; прогресс — в JOBS
    (статус-бар), итог — в NOTES. Возвращает текст для футера."""
    conflict = type_conflict_message((path for path, _disk, _src, _is_dir in plan), "перемещение")
    if conflict:
        return conflict
    if deleting_now():
        return "идёт удаление — перемещение недоступно (x — остановить)"
    option_error = rsync_option_error(allow_source_removal=True, operation="перемещения")
    if option_error:
        return f"перемещение: {option_error}"
    srcs = [src for _, _, src, _ in plan]
    dirs = [src for _, _, src, is_dir in plan if is_dir]
    source_specs = [(src, disk, is_dir) for _path, disk, src, is_dir in plan]
    source_error = verify_sources_mounted(source_specs)
    if source_error:
        return f"перемещение: {source_error}"
    script = move_script(srcs, dirs, dest, create)
    if SSH_HOST:
        argv = ["ssh", *SSH_OPTS, "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
                SSH_HOST, "sh -c " + shlex.quote(script)]
    else:
        argv = ["sh", "-c", script]
    started_at = time.time()
    errf, errpath = temp_log("log-")
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=errf, start_new_session=True)
    except OSError as e:
        try:
            append_move_log(
                plan, dest, SSH_HOST, started_at, None, 0,
                stderr_path=errpath, launch_error=str(e),
            )
        except OSError:
            pass
        if errpath:
            _unlink(errpath)
        return f"не удалось запустить: {e}"
    finally:
        if errf is not subprocess.DEVNULL:
            errf.close()

    n = len(plan)
    job = {"name": plan[0][0][-1] if n == 1 else f"{n} объектов", "cur": "",
           "done": 0, "total": total, "t0": time.monotonic(), "state": "run",
           "cancel": False, "src": None, "proc": proc, "phase": "move", "kind": "move", "fast": 0}
    JOBS[:] = [j for j in JOBS if j["state"] == "run"]
    JOBS.append(job)

    actions = []

    def handle(line, left):
        if not line:
            return left
        if line.startswith(MOVE_FAST_ITEM):
            try:
                index = int(line[len(MOVE_FAST_ITEM):])
                if 0 <= index < len(plan):
                    _tree_path, disk, source, _is_dir = plan[index]
                    actions.append({
                        "status": "moved-fast",
                        "disk": disk,
                        "source": source,
                        "destination": posixpath.join(dest, posixpath.basename(source)),
                    })
            except ValueError:
                pass
            return left
        if line.startswith(MOVE_RSYNC_SOURCE):
            try:
                index = int(line[len(MOVE_RSYNC_SOURCE):])
                if 0 <= index < len(plan):
                    _tree_path, disk, source, _is_dir = plan[index]
                    actions.append({
                        "status": "queued-rsync",
                        "disk": disk,
                        "source": source,
                    })
            except ValueError:
                pass
            return left
        if line.startswith(MOVE_RSYNC_ITEM):
            itemized = line[len(MOVE_RSYNC_ITEM):]
            code, separator, item_path = itemized.partition("|")
            if separator:
                actions.append({
                    "status": "moved-rsync",
                    "itemize": code,
                    "path": item_path,
                })
            return left
        if line.startswith(MOVE_FAST):
            try:
                job["fast"] = int(line[len(MOVE_FAST):])
            except ValueError:
                pass
            return left
        if line.startswith(MOVE_LEFT):
            try:
                return int(line[len(MOVE_LEFT):])
            except ValueError:
                return left
        m = PROG_RE.match(line)
        if m:
            job["done"] = int(m.group(1).replace(",", ""))
            if not job["total"] and int(m.group(2)) > 0:        # размер неизвестен — по процентам
                job["total"] = job["done"] * 100 // int(m.group(2))
        elif not is_rsync_status_line(line):
            job["cur"] = os.path.basename(line.rstrip("/")) or line
        return left

    def worker():
        left, buf = None, b""
        try:
            while True:
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    break
                buf += chunk
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                for raw in parts:
                    left = handle(raw.decode("utf-8", "replace").strip(), left)
        except OSError:
            pass
        if buf:
            left = handle(buf.decode("utf-8", "replace").strip(), left)
        rc = proc.wait()
        err = error_lines(errpath) if errpath else ""
        if job["cancel"]:
            note = "■ перемещение отменено (часть файлов уже перенесена)"
        elif rc == 0 and left:
            note = (f"✔ перемещено в {dest}, но в источнике осталось файлов: {left} "
                    "(они уже были в назначении, их не трогали)")
        elif rc == 0:
            note = f"✔ перемещено в {dest}"
        else:
            note = (f"перемещение завершилось с кодом {rc}" + (f" — {err}" if err else "") +
                    "; не перенесённое осталось на месте")
        if job["fast"] and rc == 0 and not job["cancel"]:
            note += f" (⚡ мгновенно: {job['fast']})"

        try:
            log_path = append_move_log(
                plan, dest, SSH_HOST, started_at, rc,
                time.monotonic() - job["t0"],
                fast=job["fast"], left=left, cancelled=job["cancel"],
                stderr_path=errpath, error_hint=err, actions=actions,
            )
            if log_path and (rc != 0 or job["cancel"] or left or err):
                note += f" [лог: {log_path}]"
        except OSError as e:
            note += f" [не удалось записать лог: {e}]"
        finally:
            if errpath:
                _unlink(errpath)

        AUTO_RESCAN.append(note)              # браузер перечитает дерево и покажет итог
        job["state"] = "done"

    threading.Thread(target=worker, daemon=True).start()
    return ""                             # статус-бар в футере появится сам

def move_items(stdscr, tree, disks, sizes, paths, known_disks=None):
    """m: спрашивает назначение на сервере, проверяет, показывает подтверждение и запускает
    перемещение в фоне. Переносятся копии со ВСЕХ дисков, где лежит строка; всё сливается
    в одну папку назначения без перезаписи."""
    if moving_now():
        return "перемещение уже идёт — x остановит его"
    if copying_now():
        return "идёт копирование — перемещение недоступно (x — остановить)"
    if deleting_now():
        return "идёт удаление — перемещение недоступно (x — остановить)"
    option_error = rsync_option_error(allow_source_removal=True, operation="перемещения")
    if option_error:
        return f"перемещение: {option_error}"
    if not paths:
        return "нечего перемещать"
    conflict = type_conflict_message(paths, "перемещение")
    if conflict:
        return conflict
    if any(len(p) < 2 for p in paths):
        return "верхнюю папку перемещать нельзя"
    chosen = set(paths)
    top = [p for p in dict.fromkeys(paths)                 # вложенные строки не нужны
           if not any(p[:i] in chosen for i in range(1, len(p)))]
    ds0 = disks.get(top[0])
    if not ds0:
        return f"{top[0][-1]}: не найден диск"
    base = f"{MOUNT}/{min(ds0)}/" + "/".join(top[0][:-1])
    text = prompt_edit(stdscr, "Переместить в [Tab]: ", base.rstrip("/") + "/",
                       completion_base=base)
    if not text:
        return "перемещение отменено"
    dest = posixpath.normpath(posixpath.join(base.rstrip("/") + "/", text))
    if has_ctl(dest):
        return "в пути назначения табы или переводы строк"
    if not dest.startswith(MOUNT + "/"):
        return f"назначение должно быть внутри {MOUNT}/"
    dest_disk = dest[len(MOUNT) + 1:].split("/")[0]
    if known_disks is not None and dest_disk not in known_disks:
        available = ", ".join(sorted(known_disks)) or "нет"
        return (f"диск назначения «{dest_disk}» не распознан — проверь имя "
                f"(доступны: {available})")

    plan, skipped, errs = [], 0, []
    for p in top:
        ds = disks.get(p, set())
        if not ds:
            errs.append(f"{p[-1]}: не найден диск")
            continue
        is_dir = isinstance(node_at(tree, p), dict)
        for disk in sorted(ds):                          # копии со ВСЕХ дисков
            src = full_path(p, disk)
            if has_ctl(src):
                errs.append(f"{p[-1]} [{disk}]: в пути табы или переводы строк")
            elif posixpath.dirname(src) == dest:
                skipped += 1
            elif dest == src or dest.startswith(src + "/"):
                errs.append(f"{p[-1]}: нельзя переместить папку в саму себя")
            else:
                plan.append((p, disk, src, is_dir))
    uniq = list(dict.fromkeys(p for p, _, _, _ in plan))   # строки дерева без дублей по дискам
    unames = [p[-1] for p in uniq]
    dup = sorted({n for n in unames if unames.count(n) > 1})
    if dup:
        errs.append(f"{', '.join(dup[:3])}: одинаковые имена в разных папках")
    if errs:
        return "; ".join(errs[:3]) + (f"; …ещё {len(errs) - 3}" if len(errs) > 3 else "")
    if not plan:
        return "всё уже лежит в этой папке"

    try:
        info = move_preflight(dest, [p[-1] for p, _, _, _ in plan])
    except RuntimeError as e:
        return f"перемещение: {e}"
    if not info["rsync"]:
        return "на сервере не найден rsync"

    multi = any(len(disks.get(p, ())) > 1 for p in uniq)
    # то, что уедет мгновенным mv (тот же диск, имени в назначении нет), в прогресс rsync не входит
    fast_idx = {i for i, (_, disk, _, _) in enumerate(plan)
                if disk == dest_disk and i not in info["exists"]}
    # у склеенной строки размер по дискам неизвестен (sizes — оценка сверху):
    # тогда общий объём не задаём, прогресс возьмётся из процентов rsync
    slow_total = 0 if multi else sum(sizes.get(p, 0) for i, (p, _, _, _) in enumerate(plan)
                                     if i not in fast_idx)
    total = sum(sizes.get(p, 0) for p in uniq)
    # свободное место нужно только для переноса на другой диск
    need = sum(sizes.get(p, 0) for p in uniq
               if any(d != dest_disk for d in disks.get(p, ())))
    low_space = info["free"] is not None and need > info["free"]
    if low_space and not multi:
        return f"не хватает места: нужно {human(need)}, свободно {human(info['free'])}"

    lines = [f"→ {dest}"]
    if not info["dir"]:
        lines.append("⚠ папки назначения нет — будет создана")
    if low_space:
        lines.append(f"⚠ места может не хватить: до {human(need)}, свободно {human(info['free'])}")
    clash = list(dict.fromkeys(plan[i][0][-1] for i in info["exists"] if 0 <= i < len(plan)))
    if clash:
        lines.append("⚠ уже есть в назначении, сливаем без перезаписи: "
                     + ", ".join(clash[:5]) + ("…" if len(clash) > 5 else ""))
    if multi:
        lines.append("ℹ переносим копии со всех дисков; одинаковые файлы с разных дисков "
                     "остаются в источнике")
    if skipped:
        lines.append(f"ℹ уже в этой папке, пропущено: {skipped}")
    if fast_idx:
        lines.append("ℹ ⚡ — мгновенно (тот же диск, без копирования)")
    for i, (p, disk, _, is_dir) in enumerate(plan):
        approx = "≤" if len(disks.get(p, ())) > 1 else " "
        lines.append(f"{'⚡' if i in fast_idx else ' '} {p[-1]}{'/' if is_dir else ''}"
                     f"  [{disk}]  {approx}{human(sizes.get(p, 0))}")
    if not confirm_lines(stdscr, lines,
                         f"Переместить {len(plan)} ({'≤' if multi else ''}{human(total)})? "
                         "y — да, любая другая — отмена"):
        return "перемещение отменено"
    return start_move(plan, dest, not info["dir"], slow_total)

# ---------- копирование к себе (rsync с сервера на этот ПК) ----------