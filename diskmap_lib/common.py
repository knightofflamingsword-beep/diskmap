"""Общие функции, удалённые команды, кэш и управление процессами."""
import calendar
from datetime import datetime
from decimal import Decimal, InvalidOperation

from .config import *

def ext(name):
    return os.path.splitext(name)[1].lower().lstrip(".")

def first_disk(disks, path):
    ds = disks.get(path)
    return min(ds) if ds else None

def scroll(cur, top, view):
    """Сдвигает верхнюю строку так, чтобы курсор оставался в видимой области."""
    return min(max(top, cur - view + 1), cur)


def navigate(key, cur, n, view):
    """Новая позиция курсора для клавиш перемещения, иначе None."""
    if key in KEY_DOWN:
        return min(cur + 1, n - 1)
    if key in KEY_UP:
        return max(cur - 1, 0)
    if key == "KEY_NPAGE":
        return min(cur + view, n - 1)
    if key == "KEY_PPAGE":
        return max(cur - view, 0)
    if key == "g":
        return 0
    if key == "G":
        return n - 1
    return None

def start(argv, **kw):
    """Popen отдельной сессией. Возвращает (процесс, '') или (None, текст ошибки)."""
    try:
        return subprocess.Popen(argv, stdin=subprocess.DEVNULL,
                                start_new_session=True, **kw), ""
    except FileNotFoundError as e:
        return None, f"не найдена программа: {e.filename}"
    except OSError as e:
        return None, f"не удалось запустить: {e}"

def _unlink(p):
    try:
        os.unlink(p)
    except OSError:
        pass

# ---------- выполнение команд ----------

def source_guard_function():
    """Shell helper: validate one source against its mounted disk and mount boundaries.

    Arguments: disk mountpoint, source path, whether the source is a directory.
    It rejects sources under a nested mount (including same-device bind mounts),
    and directories containing nested mounts. Mountinfo escapes are decoded with
    printf %b; Linux mountinfo encodes whitespace and backslashes as octal escapes.
    """
    return "\n".join([
        "guard_source() {",
        "    gs_root=$1; gs_source=$2; gs_is_dir=$3; gs_allow_missing=$4",
        '    mountpoint -q -- "$gs_root" || return 90',
        '    gs_root_real=$(realpath -e -- "$gs_root" 2>/dev/null) || return 90',
        '    gs_parent=$(realpath -e -- "$(dirname -- "$gs_source")" 2>/dev/null) || return 91',
        '    case "$gs_parent" in "$gs_root_real"|"$gs_root_real"/*) ;; *) return 91 ;; esac',
        '    if [ ! -e "$gs_source" ] && [ ! -L "$gs_source" ] && [ "$gs_allow_missing" != 1 ]; then return 92; fi',
        '    gs_candidate="$gs_parent/$(basename -- "$gs_source")"',
        '    [ -r /proc/self/mountinfo ] || return 94',
        "    gs_nested=$(awk '{print $5}' /proc/self/mountinfo | while IFS= read -r gs_encoded; do",
        '        gs_target=$(printf \'%b\' "$gs_encoded")',
        '        [ "$gs_target" = "$gs_root_real" ] && continue',
        '        case "$gs_target" in',
        '            "$gs_root_real"/*)',
        '                case "$gs_candidate" in',
        '                    "$gs_target"|"$gs_target"/*) printf \'%s\\n\' "$gs_target"; exit 0 ;;',
        '                esac',
        '                if [ "$gs_is_dir" = 1 ]; then',
        '                    case "$gs_target" in',
        '                        "$gs_candidate"/*) printf \'%s\\n\' "$gs_target"; exit 0 ;;',
        '                    esac',
        '                fi',
        '                ;;',
        '        esac',
        "    done)",
        '    [ -z "$gs_nested" ] || return 93',
        '    return 0',
        "}",
    ])


def destination_guard_function():
    """Shell helper: keep a destination inside its direct disk mount and outside nested mounts."""
    return "\n".join([
        "guard_destination() {",
        "    gd_root=$1; gd_path=$2; gd_is_dir=$3",
        '    mountpoint -q -- "$gd_root" || return 90',
        '    gd_root_real=$(realpath -e -- "$gd_root" 2>/dev/null) || return 90',
        '    gd_real=$(realpath -m -- "$gd_path" 2>/dev/null) || return 91',
        '    case "$gd_real" in "$gd_root_real"|"$gd_root_real"/*) ;; *) return 91 ;; esac',
        '    [ -r /proc/self/mountinfo ] || return 94',
        "    gd_nested=$(awk '{print $5}' /proc/self/mountinfo | while IFS= read -r gd_encoded; do",
        '        gd_target=$(printf \'%b\' "$gd_encoded")',
        '        [ "$gd_target" = "$gd_root_real" ] && continue',
        '        case "$gd_target" in',
        '            "$gd_root_real"/*)',
        '                case "$gd_real" in',
        '                    "$gd_target"|"$gd_target"/*) printf \'%s\\n\' "$gd_target"; exit 0 ;;',
        '                esac',
        '                if [ "$gd_is_dir" = 1 ]; then',
        '                    case "$gd_target" in',
        '                        "$gd_real"/*) printf \'%s\\n\' "$gd_target"; exit 0 ;;',
        '                    esac',
        '                fi',
        '                ;;',
        '        esac',
        "    done)",
        '    [ -z "$gd_nested" ] || return 93',
        '    return 0',
        "}",
    ])


def source_guard_lines(sources, allow_missing=False):
    """Shell lines that revalidate [(source, disk, is_dir)] immediately before work."""
    lines = [source_guard_function()]
    for index, (source, disk, is_dir) in enumerate(sources):
        root = posixpath.join(MOUNT or "/", disk)
        lines.append(
            f"guard_source {shlex.quote(root)} {shlex.quote(source)} "
            f"{1 if is_dir else 0} {1 if allow_missing else 0} || {{ printf 'source guard failed: {index}\\n' >&2; exit 97; }}"
        )
    return lines


def verify_sources_mounted(sources, allow_missing=False):
    """Preflight mounted-disk, canonical-parent and nested-mount checks.

    sources: iterable of (absolute source path, disk name, is_directory).
    Returns an empty string on success or a user-facing error message.
    """
    sources = list(sources)
    if not sources:
        return "не выбраны источники"
    lines = [source_guard_function()]
    for index, (source, disk, is_dir) in enumerate(sources):
        root = posixpath.join(MOUNT or "/", disk)
        lines.append(
            f"if guard_source {shlex.quote(root)} {shlex.quote(source)} "
            f"{1 if is_dir else 0} {1 if allow_missing else 0}; then printf 'OK {index}\\n'; "
            f"else rc=$?; printf 'BAD {index} %s\\n' \"$rc\"; fi"
        )
    try:
        output = run("\n".join(lines))
    except RuntimeError as exc:
        return f"проверка исходных дисков: {exc}"

    statuses = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0] == "OK":
            try:
                statuses[int(fields[1])] = 0
            except ValueError:
                pass
        elif len(fields) == 3 and fields[0] == "BAD":
            try:
                statuses[int(fields[1])] = int(fields[2])
            except ValueError:
                pass

    for index, (source, disk, _is_dir) in enumerate(sources):
        code = statuses.get(index)
        if code == 0:
            continue
        reason = {
            90: f"точка монтирования диска «{disk}» недоступна или диск размонтирован",
            91: "реальный путь источника выходит за пределы диска",
            92: "объект больше не существует",
            93: "источник пересекает вложенную точку монтирования; размонтируйте её перед операцией",
            94: "не удалось прочитать таблицу точек монтирования",
        }.get(code, "не удалось проверить исходный путь")
        return f"{source}: {reason}"
    return ""

def run_payload_size(cmd, ssh_host=None):
    """Размер аргумента команды, фактически передаваемого shell или SSH."""
    host = SSH_HOST if ssh_host is None else ssh_host
    if host:
        inner = cmd + "\n" + f"printf '{EXIT_MARK}%s\\n' \"$?\" >&2"
        payload = "sh -c " + shlex.quote(inner)
    else:
        payload = cmd
    return len(payload.encode("utf-8", "surrogateescape"))


def run(cmd, timeout=CMD_TIMEOUT):
    """Stdout команды. RuntimeError — сбой транспорта; rc != 0 — предупреждение в NOTES."""
    if SSH_HOST:
        inner = cmd + "\n" + f"printf '{EXIT_MARK}%s\\n' \"$?\" >&2"
        argv = ["ssh", *SSH_OPTS, SSH_HOST, "sh -c " + shlex.quote(inner)]
    else:
        argv = ["sh", "-c", cmd]
    try:
        p = subprocess.run(argv, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"команда не завершилась за {timeout:.0f} с")
    except OSError as e:
        raise RuntimeError(f"не удалось запустить {argv[0]}: {e}")

    out = p.stdout.decode(errors="surrogateescape")
    err = p.stderr.decode(errors="surrogateescape")
    if SSH_HOST:
        head, mark, tail = err.rpartition(EXIT_MARK)
        if not mark:                      # маркера нет — до команды дело не дошло
            raise RuntimeError(err.strip() or f"ssh вернул {p.returncode}, хост не ответил")
        err = head
        try:
            rc = int(tail.strip())
        except ValueError as exc:
            raise RuntimeError("удалённая команда вернула некорректный код завершения") from exc
    else:
        rc = p.returncode
    if rc:
        first = err.strip().splitlines()
        NOTES.append(first[0] if first else f"команда завершилась с кодом {rc}")
    return out

def take_notes():
    if not NOTES:
        return ""
    uniq = list(dict.fromkeys(NOTES))
    NOTES.clear()
    text = "; ".join(uniq[:3])
    if len(uniq) > 3:
        text += f"; …ещё {len(uniq) - 3}"
    return text if text.startswith(("✔", "■")) else "⚠ " + text

def pattern(name=None):
    base = shlex.quote(MOUNT) + "/*/"
    return base + shlex.quote(name) if name else base

def sftp_url(remote):
    """sftp://хост/путь. FFmpeg/libssh НЕ декодирует %XX — путь отдаём как есть."""
    return f"sftp://{SSH_HOST}{remote}"

def sftp_safe(remote):
    """av_url_split обрывает путь на '?' и '#' — такие файлы только через cat."""
    return "#" not in remote and "?" not in remote

def full_path(path, disk):
    return f"{MOUNT}/{disk}/" + "/".join(path)


def type_conflict_message(paths, operation):
    """Сообщение, если выбранный путь содержит конфликт «файл/каталог»."""
    selected = [tuple(path) for path in paths]
    for conflict, disks in sorted(TYPE_CONFLICTS.items()):
        if any(conflict[:len(path)] == path for path in selected):
            file_disks = ", ".join(sorted(disks.get("files", ()))) or "?"
            directory_disks = ", ".join(sorted(disks.get("directories", ()))) or "?"
            name = clean("/".join(conflict))
            return (
                f"{name}: конфликт типов — файл на [{file_disks}], "
                f"каталог на [{directory_disks}]; {operation} запрещено"
            )
    return None

# ---------- вывод на экран ----------

def clean(s):
    """Строка, пригодная для curses: без суррогатов и управляющих символов."""
    s = s.encode("utf-8", "replace").decode("utf-8")
    return "".join(c if c.isprintable() else "·" for c in s)

def add_line(win, y, text, attr=0, x=0):
    h, w = win.getmaxyx()
    if not 0 <= y < h or w < 2 or not 0 <= x < w - 1:
        return
    try:
        win.addstr(y, x, clean(text)[: w - 1 - x], attr)
    except (curses.error, UnicodeEncodeError):
        pass

def cache_dir():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    d = os.path.join(base, "diskmap")
    os.makedirs(d, mode=0o700, exist_ok=True)
    st = os.lstat(d)                      # именно lstat: симлинк не разыменовываем
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RuntimeError(f"каталог кэша небезопасен: {d}")
    if st.st_mode & 0o077:
        os.chmod(d, 0o700)
    return d

def temp_log(prefix):
    """(файл для stdout/stderr, путь). При сбое кэша — (DEVNULL, None)."""
    try:
        fd, path = tempfile.mkstemp(dir=cache_dir(), prefix=prefix)
        return os.fdopen(fd, "wb"), path
    except (OSError, RuntimeError):
        return subprocess.DEVNULL, None

def _mtime_ns(value):
    """Нормализует секунды, st_mtime_ns и GNU stat %y к наносекундам."""
    if value is None:
        return "?"
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)                 # локальный st_mtime_ns уже в наносекундах
    raw = str(value).strip()
    try:
        number = Decimal(raw)
        if not number.is_finite():
            return "?"
        # st_mtime_ns уже имеет порядок 10^18; find и stat -y возвращают секунды.
        if abs(number) >= Decimal("100000000000000"):
            return str(int(number))
        return str(int(number * Decimal(1_000_000_000)))
    except InvalidOperation:
        pass

    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\.(\d+))? ([+-]\d{4})",
        raw,
    )
    if not match:
        return "?"
    try:
        stamp = datetime.strptime(
            f"{match.group(1)} {match.group(3)}", "%Y-%m-%d %H:%M:%S %z"
        )
    except ValueError:
        return "?"
    seconds = calendar.timegm(stamp.utctimetuple())
    fraction = int((match.group(2) or "").ljust(9, "0")[:9] or "0")
    return str(seconds * 1_000_000_000 + fraction)


def cache_name(remote, name, size=None, mtime=None):
    """Имя кэша меняется при замене файла по тому же пути."""
    if size is None or mtime is None:
        try:
            if SSH_HOST:
                metadata = run(
                    f"stat -c '%s %y' -- {shlex.quote(remote)} 2>/dev/null || true"
                ).strip()
                size, sep, mtime = metadata.partition(" ")
                if not sep or not size:
                    size, mtime = "?", "?"
            else:
                st = os.stat(remote)
                size, mtime = st.st_size, st.st_mtime_ns
        except (OSError, RuntimeError):
            size, mtime = "?", "?"
    mtime = _mtime_ns(mtime)
    identity = f"{remote}\0{size}\0{mtime}".encode("utf-8", "surrogateescape")
    digest = hashlib.sha1(identity).hexdigest()[:16]
    stem, ext_ = os.path.splitext(name)
    stem = re.sub(r"[^\w.-]+", "_", stem)[:60]
    ext_ = re.sub(r"[^\w.]+", "", ext_)[:10]
    return f"{digest}-{stem}{ext_}"


def prune_cache(d, limit=CACHE_LIMIT, age=CACHE_AGE):
    now, entries, total = time.time(), [], 0
    try:
        with os.scandir(d) as it:
            for e in it:
                try:
                    st = e.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                if e.name.startswith(TEMP_PREFIXES):   # логи, плейлисты, недокачки
                    if now - st.st_mtime > 86400:
                        _unlink(e.path)
                    continue
                entries.append((st.st_mtime, st.st_size, e.path))
    except OSError:
        return
    for mtime, size, p in sorted(entries, reverse=True):
        total += size
        if now - mtime > age or total > limit:
            _unlink(p)

def fetch_to_cache(remote, dst, timeout, cancelled=None):
    """Атомарно скачивает файл по SSH; при cancelled() останавливает и ssh, и его потомков."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dst), prefix=".part-")
    argv = ["ssh", *SSH_OPTS, SSH_HOST, f"cat -- {shlex.quote(remote)}"]
    proc = None
    try:
        with os.fdopen(fd, "wb") as f, tempfile.TemporaryFile() as errf:
            proc = subprocess.Popen(
                argv, stdout=f, stderr=errf, stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            deadline = time.monotonic() + timeout if timeout is not None else None
            while proc.poll() is None:
                if cancelled is not None and cancelled():
                    _signal(proc, signal.SIGTERM)
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        _signal(proc, signal.SIGKILL)
                        proc.wait()
                    raise InterruptedError("загрузка отменена")

                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    _signal(proc, signal.SIGTERM)
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        _signal(proc, signal.SIGKILL)
                        proc.wait()
                    raise subprocess.TimeoutExpired(argv, timeout)

                try:
                    proc.wait(timeout=min(0.1, remaining) if remaining is not None else 0.1)
                except subprocess.TimeoutExpired:
                    pass

            # Не публикуем файл, если отмена пришла одновременно с завершением ssh.
            if cancelled is not None and cancelled():
                raise InterruptedError("загрузка отменена")

            if proc.returncode:
                errf.seek(0)
                msg = errf.read().decode(errors="surrogateescape").strip()
                raise RuntimeError(msg or f"cat вернул код {proc.returncode}")
        os.replace(tmp, dst)              # атомарно; готовый файл всегда целый
    except BaseException:
        if proc is not None and proc.poll() is None:
            _signal(proc, signal.SIGKILL)
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        _unlink(tmp)
        raise

# ---------- процессы ----------

def reap(procs):
    """Дожидается фоновых проигрывателей и удаляет завершившиеся из PLAYING."""
    def wait_and_forget():
        for p in procs:
            try:
                p.wait()
            finally:
                try:
                    PLAYING.remove(p)
                except ValueError:
                    pass

    threading.Thread(target=wait_and_forget, daemon=True).start()

def playing_now():
    return any(p.poll() is None for p in PLAYING)

def _signal(p, sig):
    """Сигнал всей группе: очередь — это sh + ssh + mpv, а не один процесс."""
    try:
        pgid = os.getpgid(p.pid)
    except OSError:
        pgid = None
    try:
        if pgid is not None and pgid != os.getpgrp():
            os.killpg(pgid, sig)
        else:
            p.send_signal(sig)
    except OSError:
        pass

def _kill_wait(procs):
    deadline = time.monotonic() + 3
    for p in procs:
        try:
            p.wait(timeout=max(0.05, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            _signal(p, signal.SIGKILL)
            try:
                p.wait()
            except OSError:
                pass

def stop_playback():
    procs = list(PLAYING)
    PLAYING.clear()
    alive = [p for p in procs if p.poll() is None]
    for p in alive:
        _signal(p, signal.SIGTERM)
    if alive:
        threading.Thread(target=_kill_wait, args=(alive,), daemon=True).start()
    return len(alive)

def _error_line(path, limit=8000, head=False):
    """Осмысленная строка из лога: сперва ищем похожую на ошибку.
    head=True — первые две строки (у unzip/7z причина обычно в начале, итог в конце)."""
    try:
        with open(path, "rb") as f:
            if head:
                f.seek(0)
            else:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - limit))
            data = f.read(limit)
    except OSError:
        return ""
    lines = [s.strip() for s in data.decode(errors="surrogateescape").splitlines() if s.strip()]
    if not lines:
        return ""
    if head:
        return clean(" ".join(lines[:2]))[:200]
    marks = ("error", "failed", "refus", "unsafe", "no such", "cannot", "can't", "unable",
             "ошибк", "не удал")
    bad = [s for s in lines if any(m in s.lower() for m in marks)]
    rest = [s for s in lines if not s.startswith("Exiting")]
    return clean((bad or rest or lines)[-1])[:200]

def error_lines(path, limit=12000, max_lines=4):
    """Несколько содержательных строк из stderr rsync, пригодных для футера."""
    if not path or max_lines <= 0:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - limit))
            data = f.read()
    except OSError:
        return ""
    lines = list(dict.fromkeys(
        line.strip()
        for line in data.decode(errors="surrogateescape").splitlines()
        if line.strip()
    ))
    if not lines:
        return ""
    marks = (
        "error", "failed", "refus", "unsafe", "no such", "cannot", "can't", "unable",
        "permission denied", "not permitted", "vanished", "input/output error",
        "broken pipe", "connection unexpectedly closed", "ошибк", "не удалось", "отказано",
    )
    relevant = [line for line in lines if any(mark in line.lower() for mark in marks)]
    if not relevant:
        relevant = [line for line in lines if not line.startswith("Exiting")] or lines
    return clean(" | ".join(relevant[-max_lines:]))[:600]


def spawn_player(argv, label, cleanup=()):
    """mpv отдельной сессией; лог в файл, при ненулевом коде — причина в NOTES.
    Возвращает '' или текст ошибки запуска."""
    err, log = temp_log("log-")
    p, fail = start(argv, stdout=err, stderr=err)
    if err is not subprocess.DEVNULL:
        err.close()
    if fail:
        for f in (*cleanup, *([log] if log else [])):
            _unlink(f)
        return fail
    PLAYING.append(p)

    def watch():
        try:
            rc = p.wait()
            if rc > 0:                    # <0 — наш SIGTERM/SIGKILL, не ошибка
                hint = _error_line(log) if log else ""
                note = f"{label}: mpv код {rc}" + (f" — {hint}" if hint else "")
                if log and KEEP_LOG:
                    note += f" [лог: {log}]"
                NOTES.append(note)
        finally:
            for f in (*cleanup, *([log] if log and not KEEP_LOG else [])):
                _unlink(f)
            try:
                PLAYING.remove(p)
            except ValueError:
                pass

    threading.Thread(target=watch, daemon=True).start()
    return ""

def write_playlist(entries):
    """entries: [(url|путь, заголовок)] → временный .m3u; mpv берёт имена из #EXTINF."""
    fd, path = tempfile.mkstemp(dir=cache_dir(), prefix="playlist-", suffix=".m3u")
    with os.fdopen(fd, "wb") as f:
        f.write(b"#EXTM3U\n")
        for target, title in entries:
            # surrogateescape сохраняет исходные байты имён не в UTF-8
            f.write(f"#EXTINF:0,{clean(title)}\n{target}\n".encode("utf-8", "surrogateescape"))
    return path

def fmt_time(sec):
    sec = int(max(sec, 0))
    h, rest = divmod(sec, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

def human(n):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024

# ---------- список папок и дерево ----------

__all__ = [name for name in globals() if not name.startswith("__")]
__all__ += ["_unlink", "_signal", "_kill_wait", "_error_line"]
