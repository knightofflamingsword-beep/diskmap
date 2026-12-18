"""Определение и безопасная распаковка архивов."""
from .common import *
import codecs
import zlib

TAR_FLAGS = {"gzip": "-z", "xz": "-J", "bzip2": "-j", "zstd": "--zstd"}
# zip/rar/7z читать потоком ненадёжно (нужен произвольный доступ к файлу)

FILE_KINDS = ("zip", "rar", "7z")


def extracting_now():
    return any(j["state"] == "run" for j in JOBS)


def archiving_now():
    """True, пока создаётся хотя бы один архив."""
    return any(j.get("kind") == "archive" and j["state"] == "run" for j in JOBS)


def archive_layout(sources):
    """Нормализует выбранные источники и возвращает (base, members, top_sources).

    Вложенные выбранные элементы исключаются, если их уже покрывает выбранная
    родительская папка. Пути в архиве остаются относительными к общему родителю.
    """
    unique = []
    seen = set()
    for source, is_dir in sources:
        source = posixpath.normpath(source)
        if not posixpath.isabs(source) or source == "/":
            raise ValueError(f"некорректный путь источника: {source}")
        if any(char in source for char in "\x00\n\r\t"):
            raise ValueError(f"путь содержит управляющие символы: {source}")
        if source not in seen:
            unique.append((source, bool(is_dir)))
            seen.add(source)
    if not unique:
        raise ValueError("не выбраны файлы или папки")

    # Сначала рассматриваем родителей, чтобы не добавлять в архив их дочерние элементы дважды.
    ordered = sorted(unique, key=lambda item: (item[0].count("/"), unique.index(item)))
    top = []
    for source, is_dir in ordered:
        if any(parent_is_dir and
               source.startswith(parent.rstrip("/") + "/")
               for parent, parent_is_dir in top):
            continue
        top.append((source, is_dir))

    top_set = {source for source, _ in top}
    top = [(source, is_dir) for source, is_dir in unique if source in top_set]
    base = posixpath.commonpath([posixpath.dirname(source) for source, _ in top])
    members = [posixpath.relpath(source, base) for source, _ in top]
    if any(member == ".." or member.startswith("../") for member in members):
        raise ValueError("не удалось построить относительные пути архива")
    return base, members, top


def archive_destination_guard_lines(destination, source_specs):
    """Re-check the canonical destination and prevent output inside a selected directory."""
    q = shlex.quote
    mount_glob = q(MOUNT or "/") + "/*"
    lines = [
        destination_guard_function(),
        f"dest={q(destination)}",
        'dest_parent=$(realpath -e -- "$(dirname -- "$dest")" 2>/dev/null) || '
        "{ echo 'archive destination parent cannot be resolved' >&2; exit 96; }",
        'dest_real="$dest_parent/$(basename -- "$dest")"',
        "mounted_parent=0",
        f"for disk_root in {mount_glob}; do",
        '    [ -d "$disk_root" ] || continue',
        '    mountpoint -q -- "$disk_root" || continue',
        '    disk_real=$(realpath -e -- "$disk_root" 2>/dev/null) || continue',
        '    case "$dest_parent" in "$disk_real"|"$disk_real"/*)',
        '        guard_destination "$disk_root" "$dest" 0 || { echo "archive destination crosses a nested mount" >&2; exit 96; }',
        '        mounted_parent=1 ;;',
        '    esac',
        "done",
        '[ "$mounted_parent" -eq 1 ] || { echo "archive destination is outside mounted disks" >&2; exit 96; }',
    ]
    for source, _disk, is_dir in source_specs:
        if not is_dir:
            continue
        lines.extend([
            f'source_parent=$(realpath -e -- "$(dirname -- {q(source)})" 2>/dev/null) || '
            "{ echo 'selected source directory cannot be resolved' >&2; exit 96; }",
            f'source_real="$source_parent/$(basename -- {q(source)})"',
            'case "$dest_real" in "$source_real"|"$source_real"/*) '
            "{ echo 'archive destination is inside a selected source directory' >&2; exit 96; }",
        ])
    return lines


def build_archive_script(base, members, destination, source_specs=None):
    """Shell-скрипт создаёт tar.gz во временный файл и публикует без перезаписи."""
    q = shlex.quote
    template = destination + ".diskmap.XXXXXX"
    tar_args = " ".join(q(member) for member in members)
    lines = ["set -eu"]
    if source_specs:
        lines.append(source_guard_function())
        lines.extend(source_guard_lines(source_specs)[1:])
        lines.extend(archive_destination_guard_lines(destination, source_specs))
    lines.extend([
        f"tmp=$(mktemp -- {q(template)})",
        'trap \'rm -f -- "$tmp"\' EXIT',
        'trap \'rm -f -- "$tmp"; exit 129\' HUP',
        'trap \'rm -f -- "$tmp"; exit 130\' INT',
        'trap \'rm -f -- "$tmp"; exit 143\' TERM',
        f'tar -czf "$tmp" --one-file-system -C {q(base)} -- {tar_args}',
        f'if mv -nT -- "$tmp" {q(destination)}; then',
        '    if [ -e "$tmp" ] || [ -L "$tmp" ]; then',
        f"        if [ -e {q(destination)} ] || [ -L {q(destination)} ]; then",
        '            printf \'archive destination already exists: %s\\n\' ' + q(destination) + ' >&2',
        "            exit 17",
        "        fi",
        '        printf "archive publication failed: mv returned success but did not move the temporary file\\n" >&2',
        "        exit 18",
        "    fi",
        "else",
        "    rc=$?",
        f"    if [ -e {q(destination)} ] || [ -L {q(destination)} ]; then",
        '        printf \'archive destination already exists: %s\\n\' ' + q(destination) + ' >&2',
        "        exit 17",
        "    fi",
        '    exit "$rc"',
        "fi",
        "trap - EXIT",
    ])
    return "\n".join(lines)

def create_archive(sources, destination):
    """Создаёт один .tar.gz со всеми выбранными источниками в фоновой задаче."""
    try:
        base, members, top = archive_layout(sources)
    except (TypeError, ValueError) as e:
        return str(e)

    mount = posixpath.normpath(MOUNT or "/")
    mount_prefix = mount.rstrip("/") + "/"
    destination = posixpath.normpath(destination)
    if not destination.startswith(mount_prefix):
        return f"архив должен находиться внутри {mount}/"
    if any(char in destination for char in "\x00\n\r\t"):
        return "путь архива содержит управляющие символы"

    for source, is_dir in top:
        if not source.startswith(mount_prefix):
            return f"источник находится за пределами {mount}/: {source}"
        if destination == source or (
                is_dir and destination.startswith(source.rstrip("/") + "/")):
            return f"нельзя сохранить архив внутри выбранной папки: {source}"

    parent = posixpath.dirname(destination)
    if SSH_HOST:
        checks = [
            "if ! command -v tar >/dev/null 2>&1; then printf NO_TAR; exit 0; fi",
            f"if [ ! -d {shlex.quote(parent)} ]; then printf NO_PARENT; exit 0; fi",
        ]
        for source, _ in top:
            checks.append(
                f"if [ ! -e {shlex.quote(source)} ] && [ ! -L {shlex.quote(source)} ]; "
                "then printf MISSING; exit 0; fi"
            )
        checks += [
            f"if [ -e {shlex.quote(destination)} ] || [ -L {shlex.quote(destination)} ]; "
            "then printf EXISTS; exit 0; fi",
            "printf OK",
        ]
        try:
            result = run("; ".join(checks), timeout=10).strip()
        except RuntimeError as e:
            return f"проверка архива: {e}"
        errors = {
            "NO_TAR": "на удалённом хосте не найден tar",
            "NO_PARENT": f"каталог назначения не существует: {parent}",
            "MISSING": "один из выбранных объектов больше не существует",
            "EXISTS": f"файл уже существует: {destination}",
        }
        if result != "OK":
            return errors.get(result, "не удалось проверить пути для архива")
    else:
        if not shutil.which("tar"):
            return "не найдена программа: tar"
        if not os.path.isdir(parent):
            return f"каталог назначения не существует: {parent}"
        if os.path.lexists(destination):
            return f"файл уже существует: {destination}"
        missing = next((source for source, _ in top if not os.path.lexists(source)), None)
        if missing:
            return f"объект больше не существует: {missing}"

    source_specs = []
    for source, is_dir in top:
        relative = posixpath.relpath(source, mount)
        disk = relative.split("/", 1)[0]
        if not disk or disk in (".", "..") or "/" in disk:
            return f"не удалось определить диск источника: {source}"
        source_specs.append((source, disk, is_dir))

    source_error = verify_sources_mounted(source_specs)
    if source_error:
        return f"архивация: {source_error}"

    try:
        destination_check = run(
            "\n".join(archive_destination_guard_lines(destination, source_specs))
            + "\nprintf 'DESTINATION_OK\\n'",
            timeout=10,
        ).strip()
    except RuntimeError as e:
        return f"проверка назначения архива: {e}"
    if destination_check != "DESTINATION_OK":
        return (
            "назначение архива через симлинк выходит за пределы смонтированных дисков "
            "или находится внутри выбранной папки"
        )

    if SSH_HOST:
        argv = [
            "ssh", *SSH_OPTS, "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4", SSH_HOST,
            "sh -c " + shlex.quote(
                build_archive_script(base, members, destination, source_specs=source_specs)
            ),
        ]
    else:
        argv = ["sh", "-c", build_archive_script(
            base, members, destination, source_specs=source_specs
        )]

    errf, errpath = temp_log("log-")
    try:
        proc = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=errf, start_new_session=True,
        )
    except OSError as e:
        if errpath:
            _unlink(errpath)
        return f"не удалось запустить создание архива: {e}"
    finally:
        if errf is not subprocess.DEVNULL:
            errf.close()

    label = posixpath.basename(destination)
    job = {
        "name": label, "cur": "", "done": 0, "total": 0,
        "t0": time.monotonic(), "state": "run", "cancel": False,
        "src": None, "proc": proc, "phase": "archive", "kind": "archive",
    }
    JOBS[:] = [j for j in JOBS if j["state"] == "run"]
    JOBS.append(job)

    def worker():
        rc = proc.wait()
        error = _error_line(errpath) if errpath else ""
        if errpath:
            _unlink(errpath)
        if job["cancel"]:
            note = f"■ создание архива отменено: {label}"
            NOTES.append(note)
        elif rc:
            note = f"{label}: ошибка создания архива — {error or f'код {rc}'}"
            NOTES.append(note)
        else:
            note = f"✔ создан архив: {destination}"
            AUTO_RESCAN.append(note)
        job["state"] = "done"

    threading.Thread(target=worker, daemon=True).start()
    return f"📦 создаю {label} ({len(members)} объектов)"



def cancel_jobs():
    """Прерывает все фоновые задачи (распаковку, передачу и удаление)."""
    n = 0
    for j in JOBS:
        if j["state"] == "run":
            j["cancel"] = True
            n += 1
            if j.get("src"):
                try:
                    j["src"].kill()          # разблокирует чтение, если ssh завис
                except OSError:
                    pass
            if j.get("proc"):
                _signal(j["proc"], signal.SIGTERM)   # unzip/unrar/7z на второй стадии
    return n

def archive_kind(remote):
    """Определяет ZIP/RAR/7z напрямую, сжатый tar — через распознавание содержимого.

    `file -z` разжимает файл перед определением типа. Для ZIP это может скрыть сигнатуру
    архива и вернуть тип вложенного текста (например, ASCII text), поэтому сначала
    обязательно проверяем обычный вывод `file -b`.
    """
    q = shlex.quote(remote)
    plain = run(f"file -b -- {q} 2>/dev/null").lower()

    if "7-zip archive" in plain:
        return "7z"
    if "rar archive" in plain:
        return "rar"
    if "zip archive" in plain or "java archive" in plain:
        return "zip"
    if "tar archive" in plain:
        return "tar"

    # Для gzip/xz/bzip2/zstd-обёрток file -b видит только компрессор.
    if any(marker in plain for marker in
           ("gzip compressed", "xz compressed", "bzip2 compressed", "zstandard compressed",
            "zstd compressed")):
        deep = run(f"file -bz -- {q} 2>/dev/null").lower()
        if "tar archive" in deep:
            # Компрессор надёжнее брать из plain: file -bz на части версий
            # отдаёт только "POSIX tar archive" без метки компрессора.
            for kind, marker in (("gzip", "gzip compressed"),
                                 ("xz", "xz compressed"),
                                 ("bzip2", "bzip2 compressed"),
                                 ("zstd", "zstandard compressed"),
                                 ("zstd", "zstd compressed")):
                if marker in plain:
                    return kind
            return "tar"
    return None

def extract_status(width):
    """Строка статуса активной фоновой задачи для футера или пустая строка."""
    active = [j for j in JOBS if j["state"] == "run"]
    if not active:
        return ""
    j = active[0]
    done, total = j["done"], j["total"]
    elapsed = max(time.monotonic() - j["t0"], 0.001)
    speed = done / elapsed
    more = f" +{len(active) - 1}" if len(active) > 1 else ""
    phase = j.get("phase")
    icon = {"get": "⬇", "unpack": "📦", "archive": "📦",
            "move": "🚚", "delete": "🗑"}.get(phase, "⏳")
    if phase == "unpack":                    # распаковщик прогресса не отдаёт
        frac = None
        right = f" распаковка… {fmt_time(elapsed)}{more}"
    elif phase == "archive":
        frac = None
        right = f" создание архива… {fmt_time(elapsed)}{more}"
    elif phase == "delete":
        frac = min(done / total, 1.0) if total else None
        right = f" удаление {done}/{total} объектов{more}"
    elif total:
        frac = min(done / total, 1.0)
        eta = fmt_time((total - done) / speed) if speed > 0 and done else "--:--"
        right = (f" {frac * 100:3.0f}%  {human(done)}/{human(total)}  "
                 f"{human(speed)}/s  ETA {eta}{more}")
    else:
        frac = None
        right = f" {human(done)}  {human(speed)}/s{more}"
    room = width - 1
    label = f"{icon} {clean(j.get('cur') or j['name'])[:24]} "
    if room - len(label) - len(right) - 2 < 10:
        label = f"{icon} "
    if room - len(label) - len(right) - 2 < 10:
        if frac is not None:
            right = f" {frac * 100:3.0f}%"
        else:
            right = f" {fmt_time(elapsed)}" if phase in ("unpack", "archive") else f" {human(done)}"
    barw = max(room - len(label) - len(right) - 2, 3)
    if frac is not None:
        fill = int(barw * frac)
        bar = "█" * fill + "░" * (barw - fill)
    else:                                    # размер неизвестен — бегущий блок
        cells = ["░"] * barw
        start_ = int(elapsed * 6) % barw
        for i in range(min(4, barw)):
            cells[(start_ + i) % barw] = "█"
        bar = "".join(cells)
    return f"{label}[{bar}]{right}"

def _zip_unicode_path(info):
    """Возвращает имя из Unicode Path extra field (0x7075), если CRC совпадает."""
    extra = info.extra
    while len(extra) >= 4:
        kind = int.from_bytes(extra[:2], "little")
        size = int.from_bytes(extra[2:4], "little")
        data, extra = extra[4:4 + size], extra[4 + size:]
        if kind == 0x7075 and len(data) > 5 and data[0] == 1:
            crc = zlib.crc32(info.orig_filename.encode("cp437"))
            if int.from_bytes(data[1:5], "little") == crc:
                try:
                    return data[5:].decode("utf-8")
                except UnicodeDecodeError:
                    return None
    return None


def _zip_filename(info, explicit_encoding=None):
    """Декодирует имя ZIP; UTF-8-флаг и Unicode Path имеют приоритет."""
    if info.flag_bits & 0x800:
        return info.filename

    unicode_name = _zip_unicode_path(info)
    if unicode_name:
        return unicode_name

    # orig_filename сохраняет имя, декодированное zipfile из исходных байтов CP437.
    # Используем его, даже если Python уже заменил filename значением из 0x7075.
    raw = info.orig_filename.encode("cp437")
    if explicit_encoding:
        try:
            return raw.decode(explicit_encoding)
        except UnicodeDecodeError:
            pass

    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp866")


def safe_extract_zip(archive, dest, cancelled=lambda: False):
    """Распаковывает ZIP без следования по симлинкам и без перезаписи.

    Пути из архива проверяются до записи. Каждый каталог открывается через dir_fd
    с O_NOFOLLOW, а файлы создаются эксклюзивно (O_EXCL), поэтому уже существующие
    файлы и символьные ссылки не могут перенаправить запись за пределы dest.
    Символьные ссылки и специальные типы файлов из ZIP намеренно пропускаются.
    Возвращает (извлечено, пропущено, ошибки, отменено).
    """
    root = os.path.realpath(dest)
    os.makedirs(root, exist_ok=True)
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                  | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0))
    root_fd = os.open(root, dir_flags)
    extracted = skipped = 0
    errors = []

    def open_dirs(parts):
        """Открывает/создаёт цепочку каталогов относительно уже открытого dir fd."""
        fd = os.dup(root_fd)
        try:
            for part in parts:
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
                child_fd = os.open(part, dir_flags, dir_fd=fd)
                os.close(fd)
                fd = child_fd
            return fd
        except BaseException:
            os.close(fd)
            raise

    explicit_encoding = os.environ.get("DISKMAP_ZIP_ENCODING", "").strip()
    if explicit_encoding:
        try:
            explicit_encoding = codecs.lookup(explicit_encoding).name
        except LookupError:
            NOTES.append(
                f"неизвестная кодировка DISKMAP_ZIP_ENCODING={explicit_encoding!r}; "
                "использую UTF-8/CP866"
            )
            explicit_encoding = None

    try:
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                if cancelled():
                    return extracted, skipped, errors, True

                raw = _zip_filename(info, explicit_encoding)
                info.filename = raw
                # ZIP использует '/' независимо от ОС. Обратный слеш, абсолютные
                # пути, drive-letter и '..' отвергаем, не пытаясь нормализовать.
                if (not raw or raw.startswith(("/", "\\")) or "\\" in raw
                        or "\x00" in raw):
                    skipped += 1
                    continue
                is_dir = info.is_dir()
                trimmed = raw[:-1] if is_dir and raw.endswith("/") else raw
                parts = trimmed.split("/")
                if (not trimmed or any(part in ("", ".", "..") for part in parts)
                        or re.match(r"^[A-Za-z]:", parts[0])):
                    skipped += 1
                    continue

                mode = (info.external_attr >> 16) & 0xFFFF
                kind = stat.S_IFMT(mode)
                if kind == stat.S_IFLNK or kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    skipped += 1
                    continue
                if kind == stat.S_IFDIR:
                    is_dir = True

                try:
                    if is_dir:
                        fd = open_dirs(parts)
                        os.close(fd)
                        continue

                    parent_fd = open_dirs(parts[:-1])
                    out_fd = None
                    try:
                        try:
                            out_fd = os.open(parts[-1], file_flags, 0o666, dir_fd=parent_fd)
                        except FileExistsError:
                            skipped += 1
                            continue
                        target = os.fdopen(out_fd, "wb")
                        out_fd = None                    # fd теперь принадлежит target
                        with target:
                            with zf.open(info, "r") as source:
                                while True:
                                    if cancelled():
                                        raise InterruptedError("распаковка отменена")
                                    chunk = source.read(1024 * 1024)
                                    if not chunk:
                                        break
                                    target.write(chunk)
                        extracted += 1
                    except InterruptedError:
                        if out_fd is not None:
                            os.close(out_fd)
                        try:
                            os.unlink(parts[-1], dir_fd=parent_fd)
                        except OSError:
                            pass
                        raise
                    except Exception as e:  # повреждённый/зашифрованный элемент
                        if out_fd is not None:
                            os.close(out_fd)
                        try:
                            os.unlink(parts[-1], dir_fd=parent_fd)
                        except OSError:
                            pass
                        errors.append(f"{raw}: {e}")
                    finally:
                        os.close(parent_fd)
                except InterruptedError:
                    return extracted, skipped, errors, True
                except OSError as e:
                    # Например, в уже существующем пути находится симлинк/файл.
                    # Элемент пропускается; по такому пути запись не выполняется.
                    skipped += 1
                    errors.append(f"{raw}: {e}")
    finally:
        os.close(root_fd)

    return extracted, skipped, errors, False

def pick_extractor(kind):
    """(функция(архив, папка) → argv, допустимые коды возврата) первого найденного
    распаковщика. Если ни одного нет — (None, подсказка)."""
    sz = next((t for t in ("7zz", "7z", "7za", "7zr") if shutil.which(t)), None)
    bsd = "bsdtar" if shutil.which("bsdtar") else None
    cands = []
    if kind == "zip" and shutil.which("unzip"):
        # -n: никогда не перезаписывать существующие файлы.
        cands.append((lambda a, d: ["unzip", "-n", "-q", a, "-d", d], (0, 1)))   # 1 = предупреждения/пропуски
    if kind == "rar":
        if shutil.which("unrar"):
            # -o-: пропускать уже существующие файлы, -y: не задавать вопросы.
            cands.append((lambda a, d: ["unrar", "x", "-y", "-idq", "-o-", a, d + "/"], (0,)))
        if shutil.which("unar"):
            # -s / --force-skip: безопасно пропустить совпадающие имена.
            cands.append((lambda a, d: ["unar", "-q", "-s", "-o", d, a], (0,)))
    if sz:
        # -aos: пропускать существующие файлы.
        cands.append((lambda a, d: [sz, "x", "-y", "-aos", f"-o{d}", a], (0,)))
    if bsd:
        # -k: сохранять существующие файлы.
        cands.append((lambda a, d: [bsd, "-k", "-xf", a, "-C", d], (0,)))
    if cands:
        return cands[0]
    need = {"zip": "unzip, 7z или bsdtar", "rar": "unrar, unar или 7z", "7z": "7z или bsdtar"}
    return None, f"для {kind} нужна программа: {need[kind]}"

def extract_via_file(remote, name, kind, dest, total):
    """zip/rar/7z: по SSH сначала докачиваем архив во временный файл в dest (там точно
    есть место), затем распаковываем и удаляем его. Две стадии в статус-баре:
    ⬇ скачивание (с процентами) и 📦 распаковка (бегущий блок)."""
    if kind == "zip":
        build, ok_rcs = None, (0,)
    else:
        build, ok_rcs = pick_extractor(kind)
        if not build:
            return ok_rcs                    # здесь — подсказка, чего не хватает
    src = out = part = None
    fd = None
    try:
        if SSH_HOST:
            pfd, part = tempfile.mkstemp(dir=dest, prefix=".diskmap-", suffix=f".{kind}")
            out = os.fdopen(pfd, "wb")
            src = subprocess.Popen(
                ["ssh", *SSH_OPTS, SSH_HOST, f"cat -- {shlex.quote(remote)}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            fd = src.stdout.fileno()
    except OSError as e:
        if out:
            out.close()
        if part:
            _unlink(part)
        return f"{name}: {e}"

    job = {"name": name, "done": 0, "total": total, "t0": time.monotonic(),
           "state": "run", "cancel": False, "src": src, "proc": None,
           "phase": "get" if SSH_HOST else "unpack"}
    JOBS[:] = [j for j in JOBS if j["state"] == "run"]
    JOBS.append(job)

    def finish(note):
        if part:
            _unlink(part)
        NOTES.append(note)                   # сначала сообщение, потом снимаем статус
        job["state"] = "done"

    def worker():
        archive = part or remote
        if SSH_HOST:
            fail = ""
            try:
                while not job["cancel"]:
                    chunk = os.read(fd, 65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    job["done"] += len(chunk)
            except OSError as e:             # например, на диске кончилось место
                fail = str(e)
            try:
                out.close()
            except OSError as e:
                fail = fail or str(e)
            if job["cancel"] or fail:
                src.kill()
            src_rc = src.wait()
            if job["cancel"]:
                return finish(f"■ {name}: скачивание отменено")
            if fail:
                return finish(f"{name}: {fail}")
            if src_rc:
                return finish(f"{name}: ssh/cat завершился с кодом {src_rc}, архив скачан не целиком")
            job["phase"], job["done"], job["total"] = "unpack", 0, 0
            job["t0"] = time.monotonic()

        if kind == "zip":
            try:
                count, skipped, errors, was_cancelled = safe_extract_zip(
                    archive, dest, cancelled=lambda: job["cancel"])
            except Exception as e:              # noqa: BLE001 — ошибка архива/файловой системы
                return finish(f"{name}: ошибка безопасной ZIP-распаковки — {e}")
            if was_cancelled or job["cancel"]:
                finish(f"■ {name}: распаковка отменена (извлечённые файлы оставлены)")
            elif errors:
                hint = "; ".join(clean(e) for e in errors[:2])
                more = f"; …ещё {len(errors) - 2}" if len(errors) > 2 else ""
                finish(f"✔ {name}: извлечено {count}, пропущено {skipped}; ошибки: {hint}{more}")
            elif skipped:
                finish(f"✔ {name}: извлечено {count}, пропущено {skipped} (ссылки/существующие пути)")
            else:
                finish(f"✔ {name} распакован в {dest}")
            return

        errf, errpath = temp_log("log-")
        try:
            proc = subprocess.Popen(build(archive, dest), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=errf,
                                    start_new_session=True)
        except OSError as e:
            if errpath:
                _unlink(errpath)
            return finish(f"{name}: не удалось запустить: {e}")
        finally:
            if errf is not subprocess.DEVNULL:
                errf.close()
        job["proc"] = proc
        if job["cancel"]:                    # отмену нажали, пока процесс запускался
            _signal(proc, signal.SIGTERM)
        rc = proc.wait()
        err = _error_line(errpath, head=True) if errpath else ""
        if errpath:
            _unlink(errpath)
        if job["cancel"]:
            finish(f"■ {name}: распаковка отменена (файлы в {dest} могут быть неполными)")
        elif rc not in ok_rcs:
            finish(f"{name}: ошибка распаковки — {err or f'код {rc}'}")
        elif rc:
            finish(f"✔ {name} распакован в {dest} (есть предупреждения)")
        else:
            finish(f"✔ {name} распакован в {dest}")

    threading.Thread(target=worker, daemon=True).start()
    if SSH_HOST:
        return f"⬇ скачиваю {name} ({kind}) → {dest}"
    return f"📦 распаковываю {name} ({kind}) → {dest}"

def extract(remote, name, kind, dest, total=0):
    """Распаковка в фоне. tar: источник → (python, считает байты) → tar -x в папку dest
    на этой машине; zip/rar/7z — через extract_via_file. Прогресс — в JOBS, итог — в NOTES.
    Возвращает текст для футера."""
    dest = os.path.abspath(os.path.expanduser(dest or EXTRACT_DEFAULT))
    if any(char in dest for char in "\x00\n\r\t"):
        return "в пути назначения управляющие символы"
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as e:
        return f"{dest}: {e}"
    if kind in FILE_KINDS:
        return extract_via_file(remote, name, kind, dest, total)
    # --skip-old-files продолжает распаковку, но никогда не заменяет существующие файлы.
    tar_argv = ["tar", "-x", "-f", "-", "-C", dest, "--no-same-owner", "--skip-old-files"]
    if kind in TAR_FLAGS:
        tar_argv.append(TAR_FLAGS[kind])

    src = infile = None
    try:
        if SSH_HOST:
            src = subprocess.Popen(
                ["ssh", *SSH_OPTS, SSH_HOST, f"cat -- {shlex.quote(remote)}"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
            fd = src.stdout.fileno()
        else:
            infile = open(remote, "rb", buffering=0)
            fd = infile.fileno()
    except OSError as e:
        return f"{name}: {e}"

    errf, errpath = temp_log("log-")
    try:
        tar = subprocess.Popen(tar_argv, stdin=subprocess.PIPE,
                               stdout=subprocess.DEVNULL, stderr=errf)
    except OSError as e:
        if src:
            src.kill()
            src.wait()
        if infile:
            infile.close()
        if errpath:
            _unlink(errpath)
        if isinstance(e, FileNotFoundError):
            return f"не найдена программа: {e.filename}"
        return f"не удалось запустить: {e}"
    finally:
        if errf is not subprocess.DEVNULL:
            errf.close()

    job = {"name": name, "done": 0, "total": total, "t0": time.monotonic(),
           "state": "run", "cancel": False, "src": src, "proc": tar}
    JOBS[:] = [j for j in JOBS if j["state"] == "run"]    # старые завершённые не копим
    JOBS.append(job)

    def worker():
        aborted = False
        try:
            while not job["cancel"]:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                tar.stdin.write(chunk)
                job["done"] += len(chunk)
        except OSError:                       # tar закрылся раньше времени
            aborted = True
        try:
            tar.stdin.close()
        except OSError:
            aborted = True
        if job["cancel"]:
            tar.terminate()
        if (job["cancel"] or aborted) and src:
            src.kill()
        rc = tar.wait()
        src_rc = src.wait() if src else 0
        if infile:
            infile.close()
        err = _error_line(errpath) if errpath else ""
        if errpath:
            _unlink(errpath)
        if job["cancel"]:
            note = f"■ {name}: распаковка отменена (файлы в {dest} могут быть неполными)"
        elif rc:
            note = f"{name}: ошибка распаковки — {err or f'код {rc}'}"
        elif src_rc:
            note = f"{name}: ssh/cat завершился с кодом {src_rc}, архив мог прийти не целиком"
        else:
            note = f"✔ {name} распакован в {dest}"
        NOTES.append(note)                    # сначала сообщение, потом снимаем статус
        job["state"] = "done"

    threading.Thread(target=worker, daemon=True).start()
    return f"⏳ распаковываю {name} ({kind}) → {dest}"

# ---------- выделение и открытие ----------
