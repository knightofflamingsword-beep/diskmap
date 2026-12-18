"""Удаление выбранных объектов с дисков."""
from ..common import *
from ..dialogs import confirm_lines
from ..archives import extracting_now
from .transfer import *
from ..operation_log import append_delete_log

KEY_DELETE = ("d",)

def delete_source_allowed(src, disk):
    """True только для объекта строго внутри корня указанного диска в MOUNT."""
    if (not disk or disk in (".", "..") or "/" in disk
            or not posixpath.isabs(src)):
        return False
    mount = posixpath.normpath(MOUNT or "/")
    root = posixpath.normpath(posixpath.join(mount, disk))
    source = posixpath.normpath(src)
    return source.startswith(root.rstrip("/") + "/")

def delete_script(sources, source_specs=None):
    """Удаляет перечисленные пути; при source_specs повторно проверяет mount boundaries."""
    lines = ["failed=0"]
    specs = list(source_specs) if source_specs is not None else None
    if specs is not None:
        if len(specs) != len(sources):
            raise ValueError("source_specs must match sources")
        lines.append(source_guard_function())

    for i, src in enumerate(sources):
        body = [
            f"s={shlex.quote(src)}",
            f"printf 'START {i}\\n'",
            'if [ -e "$s" ] || [ -L "$s" ]; then',
            f"    if rm --one-file-system -rf -- \"$s\"; then printf 'OK {i}\\n'; "
            f"else printf 'ERR {i}\\n'; failed=1; fi",
            f"else printf 'MISS {i}\\n'",
            "fi",
        ]
        if specs is None:
            lines.extend(body)
        else:
            _source, disk, is_dir = specs[i]
            root = posixpath.join(MOUNT or "/", disk)
            lines.extend([
                f"if guard_source {shlex.quote(root)} {shlex.quote(src)} "
                f"{1 if is_dir else 0} 1; then",
                *("    " + line for line in body),
                "else",
                "    guard_rc=$?",
                f"    printf 'ERR {i}\\n'",
                f"    printf 'source guard failed for item {i} (code %s)\\n' \"$guard_rc\" >&2",
                "    failed=1",
                "fi",
            ])
    lines.append('exit "$failed"')
    return "\n".join(lines)

def start_delete(plan):
    """plan: [(путь, диск, источник, это_папка)]. Удаляет в фоне и запускает пересканирование."""
    conflict = type_conflict_message((path for path, _disk, _src, _is_dir in plan), "удаление")
    if conflict:
        return conflict
    if extracting_now():
        return "идёт фоновая задача — удаление недоступно (x — остановить)"
    if not plan:
        return "нечего удалять"
    sources = []
    for path, disk, src, is_dir in plan:
        if len(path) == 1 and is_dir:
            return "отказ: верхнюю папку диска удалять нельзя"
        if has_ctl(src) or not delete_source_allowed(src, disk):
            return f"отказ: путь удаления вне диска {disk} или содержит управляющие символы: {src}"
        if src != full_path(path, disk):
            return f"отказ: путь не соответствует выбранному объекту: {src}"
        sources.append(src)

    source_specs = [(src, disk, is_dir) for _path, disk, src, is_dir in plan]
    source_error = verify_sources_mounted(source_specs, allow_missing=True)
    if source_error:
        return f"удаление: {source_error}"

    script = delete_script(sources, source_specs=source_specs)
    if SSH_HOST:
        argv = ["ssh", *SSH_OPTS, "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
                SSH_HOST, "sh -c " + shlex.quote(script)]
    else:
        argv = ["sh", "-c", script]
    started_at = time.time()
    started_mono = time.monotonic()
    errf, errpath = temp_log("log-")
    launch_error = None
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=errf, start_new_session=True)
    except OSError as exc:
        launch_error = exc
    finally:
        if errf is not subprocess.DEVNULL:
            errf.close()

    if launch_error is not None:
        actions = [
            {"status": "not-started", "disk": disk, "source": src}
            for _path, disk, src, _is_dir in plan
        ]
        try:
            log_path = append_delete_log(
                plan, SSH_HOST, started_at, None, 0,
                actions=actions, stderr_path=errpath,
                launch_error=str(launch_error),
            )
        except OSError:
            log_path = None
        finally:
            if errpath:
                _unlink(errpath)
        note = f"не удалось запустить удаление: {launch_error}"
        if log_path:
            note += f" [лог: {log_path}]"
        return note

    job = {"name": plan[0][0][-1] if len(plan) == 1 else f"{len(plan)} объектов",
           "cur": "", "done": 0, "total": len(plan), "t0": time.monotonic(),
           "state": "run", "cancel": False, "src": None, "proc": proc,
           "phase": "delete", "kind": "delete"}
    JOBS[:] = [j for j in JOBS if j["state"] == "run"]
    JOBS.append(job)

    outcomes = {"ok": 0, "err": 0, "miss": 0}
    item_status = {}

    def handle(line):
        status, _, raw_idx = line.partition(" ")
        if status not in ("START", "OK", "ERR", "MISS"):
            return
        try:
            idx = int(raw_idx)
        except ValueError:
            return
        if not 0 <= idx < len(plan):
            return
        if status == "START":
            item_status[idx] = "started"
            job["cur"] = plan[idx][0][-1]
        else:
            item_status[idx] = {
                "OK": "deleted",
                "ERR": "error",
                "MISS": "missing",
            }[status]
            outcomes[status.lower()] += 1
            job["done"] = sum(outcomes.values())

    def worker():
        buf = b""
        try:
            while True:
                chunk = os.read(proc.stdout.fileno(), 4096)
                if not chunk:
                    break
                buf += chunk
                parts = re.split(rb"[\r\n]", buf)
                buf = parts.pop()
                for raw in parts:
                    handle(raw.decode("utf-8", "replace").strip())
        except OSError:
            pass
        if buf:
            handle(buf.decode("utf-8", "replace").strip())
        try:
            proc.stdout.close()
        except OSError:
            pass
        rc = proc.wait()
        err = error_lines(errpath, max_lines=4) if errpath else ""
        actions = []
        for index, (_path, disk, source, is_dir) in enumerate(plan):
            status = item_status.get(index, "not-started")
            if status == "started":
                status = "interrupted"
            actions.append({
                "status": status,
                "disk": disk,
                "type": "directory" if is_dir else "file",
                "source": source,
            })

        if job["cancel"]:
            note = (f"■ удаление прервано: удалено объектов {outcomes['ok']} из {len(plan)}; "
                    "часть текущей папки могла быть удалена")
        elif outcomes["err"] or rc:
            note = (f"удаление завершилось частично: успешно {outcomes['ok']} из {len(plan)}"
                    + (f"; {err}" if err else f"; код {rc}"))
        elif outcomes["miss"]:
            note = (f"✔ удалено объектов: {outcomes['ok']} "
                    f"(ещё {outcomes['miss']} уже отсутствовали)")
        else:
            note = f"✔ удалено объектов: {outcomes['ok']}"

        try:
            log_path = append_delete_log(
                plan,
                SSH_HOST,
                started_at,
                rc,
                time.monotonic() - started_mono,
                actions=actions,
                cancelled=job["cancel"],
                stderr_path=errpath,
                error_hint=err,
            )
            if log_path and (rc != 0 or job["cancel"] or outcomes["err"] or err):
                note += f" [лог: {log_path}]"
        except OSError as exc:
            note += f" [не удалось записать лог: {exc}]"
        finally:
            if errpath:
                _unlink(errpath)

        AUTO_RESCAN.append(note)
        job["state"] = "done"

    threading.Thread(target=worker, daemon=True).start()
    return ""

def delete_items(stdscr, tree, disks, sizes, paths):
    """d: безвозвратно удаляет выбранные объекты со всех дисков, где они существуют."""
    if extracting_now():
        return "идёт фоновая задача — удаление недоступно (x — остановить)"
    if not paths:
        return "нечего удалять"
    conflict = type_conflict_message(paths, "удаление")
    if conflict:
        return conflict
    if any(len(p) == 1 and isinstance(node_at(tree, p), dict) for p in paths):
        return "верхнюю папку диска удалять нельзя"

    chosen = set(paths)
    top = [p for p in dict.fromkeys(paths)
           if not any(p[:i] in chosen for i in range(1, len(p)))]
    plan, errs = [], []
    for path in top:
        ds = disks.get(path, set())
        if not ds:
            errs.append(f"{path[-1]}: не найден диск")
            continue
        is_dir = isinstance(node_at(tree, path), dict)
        for disk in sorted(ds):                 # удаляем все физические копии этой строки
            src = full_path(path, disk)
            if has_ctl(src):
                errs.append(f"{path[-1]} [{disk}]: в пути табы или переводы строк")
            elif not delete_source_allowed(src, disk):
                errs.append(f"{path[-1]} [{disk}]: путь выходит за пределы диска")
            else:
                plan.append((path, disk, src, is_dir))
    if errs:
        return "; ".join(errs[:3]) + (f"; …ещё {len(errs) - 3}" if len(errs) > 3 else "")
    if not plan:
        return "нечего удалять"

    lines = ["⚠ УДАЛЕНИЕ БЕЗВОЗВРАТНОЕ — корзины нет"]
    if len(plan) != len(top):
        lines.append(f"ℹ будет удалено физических копий: {len(plan)}")
    for path in top:
        selected = [(disk, src, is_dir) for p, disk, src, is_dir in plan if p == path]
        disks_text = ", ".join(disk for disk, _, _ in selected)
        is_dir = isinstance(node_at(tree, path), dict)
        lines.append(f"  {path[-1]}{'/' if is_dir else ''}  [{disks_text}]  "
                     f"{human(sizes.get(path, 0))}")
        if len(selected) > 1:
            lines.append(f"    ℹ удалим копии со всех дисков: {disks_text}")
    question = (f"Безвозвратно удалить {len(top)} объектов / {len(plan)} копий? "
                "y — удалить, любая другая клавиша — отмена")
    if not confirm_lines(stdscr, lines, question):
        return "удаление отменено"
    return start_delete(plan)


# ---------- размеры ----------
