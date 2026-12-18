"""Воспроизведение, просмотр изображений и боковое превью."""
from .common import *

def play(items):
    """items: [(remote, name, disk)]. Один файл — прямой mpv, несколько — плейлист.
    Режим cat (или имя с '#'/'?') — очередь из ssh cat | mpv."""
    stopped = stop_playback()
    tail = " [предыдущий остановлен]" if stopped else ""
    n = len(items)
    cat = bool(SSH_HOST) and (STREAM == "cat" or any(not sftp_safe(r) for r, _, _ in items))
    flags = [*MPV_FLAGS, *MPV_EXTRA]

    if cat:
        opts = " ".join(shlex.quote(o) for o in SSH_OPTS)
        host, fl = shlex.quote(SSH_HOST), " ".join(shlex.quote(o) for o in flags)
        lines = []
        for remote, name, _ in items:
            # двойное экранирование: для удалённого shell и для локального sh
            rcmd = shlex.quote("cat -- " + shlex.quote(remote))
            title = shlex.quote(f"--force-media-title={name}")
            lines.append(f"ssh {opts} {host} {rcmd} | mpv {fl} {title} -")
        p, err = start(["sh", "-c", "\n".join(lines)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if err:
            return err
        PLAYING.append(p)
        reap([p])
    else:
        entries = [(sftp_url(r) if SSH_HOST else os.path.abspath(r), name)
                   for r, name, _ in items]
        argv, cleanup, label = ["mpv", *flags], (), f"плейлист ({n})"
        if n == 1:
            label = entries[0][1]
            argv += [f"--force-media-title={label}", entries[0][0]]
        else:
            argv += [t for t, _ in entries]
            # .m3u построчный: переводы строк и краевые пробелы в путях его ломают
            if PLAYLIST_MODE == "m3u" and all(
                    "\n" not in t and "\r" not in t and t == t.strip() for t, _ in entries):
                try:
                    plist = write_playlist(entries)
                except (OSError, RuntimeError):
                    pass                      # нет кэша — играем прямо из аргументов
                else:
                    # без этого флага mpv считает sftp:// "unsafe" и не открывает записи
                    argv = ["mpv", *flags, "--load-unsafe-playlists", f"--playlist={plist}"]
                    cleanup = (plist,)
        err = spawn_player(argv, label, cleanup)
        if err:
            return err

    if n == 1:
        note = " (cat: имя с #/?)" if cat and STREAM == "sftp" else ""
        return f"▶ {items[0][1]} [{items[0][2]}]{note}{tail}"
    return f"▶ {n} файлов ({'очередь' if cat else 'плейлист'}){tail}"

# ---------- изображения ----------

def launch_viewer(targets, message):
    """mpv: картинки листаются клавишами < и >."""
    p, err = start(["mpv", "--image-display-duration=inf",
                    "--video-unscaled=downscale-big", "--", *targets],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if err:
        return err
    PLAYING.append(p)
    reap([p])
    return message

def view_many(stdscr, items):
    """Открывает изображения в одном mpv: напрямую через SFTP или локально.
    Для удалённых путей с #/? использует кэш как запасной вариант.
    """
    if not items:
        return "нечего открывать"

    n = len(items)
    label = f"{items[0][1]} [{items[0][2]}]" if n == 1 else f"{n} изображений"

    if not SSH_HOST:
        targets = [remote for remote, _, _ in items]
        return launch_viewer(targets, f"🖼 {label}")

    # Безопасные пути сразу передаём mpv через SFTP.
    targets = [None] * n
    pending = []

    for i, (remote, name, _) in enumerate(items):
        if sftp_safe(remote):
            targets[i] = sftp_url(remote)
        else:
            pending.append((i, remote, name))

    # Все изображения доступны напрямую — ничего не скачиваем.
    if not pending:
        return launch_viewer(targets, f"🖼 {label}")

    # Кэш нужен только для имён с # или ?.
    try:
        d = cache_dir()
    except (OSError, RuntimeError) as e:
        return f"кэш недоступен: {e}"

    jobs = [
        (i, remote, os.path.join(d, cache_name(remote, name)), name)
        for i, remote, name in pending
    ]

    cancel = threading.Event()
    state = {"i": 0, "name": "", "errors": []}

    def worker():
        for j, (i, remote, dst, name) in enumerate(jobs, 1):
            if cancel.is_set():
                return

            state["i"], state["name"] = j, name

            try:
                if not (os.path.isfile(dst) and os.path.getsize(dst)):
                    fetch_to_cache(remote, dst, FETCH_TIMEOUT, cancelled=cancel.is_set)
                if cancel.is_set():
                    return
                targets[i] = dst
            except InterruptedError:
                if not cancel.is_set():
                    state["errors"].append("загрузка прервана")
                return
            except Exception as e:       # noqa: BLE001
                state["errors"].append(str(e))

    th = threading.Thread(target=worker, daemon=True)
    th.start()

    frames, k = "|/-\\", 0
    stdscr.timeout(120)

    try:
        while th.is_alive():
            stdscr.erase()
            add_line(
                stdscr, 0,
                f"Загружаю {state['i']}/{len(jobs)}: "
                f"{state['name']} {frames[k % 4]}  Esc/q — отмена"
            )
            stdscr.refresh()
            k += 1

            if stdscr.getch() in (27, ord("q")):
                cancel.set()
                available = sum(t is not None for t in targets)
                return f"показ отменён ({available} из {n} доступно)"
    finally:
        stdscr.timeout(-1)

    available = [t for t in targets if t is not None]
    errors = state["errors"]

    if not available:
        return (
            f"{items[0][1]}: {errors[0]}"
            if n == 1 and errors
            else "изображения не загружены"
        )

    msg = f"🖼 {label}" if n == 1 else f"🖼 {len(available)} из {n}"

    if errors:
        msg += f" (ошибок загрузки: {len(errors)})"

    return launch_viewer(available, msg)

# ---------- превью картинок (ueberzugpp) ----------

class Preview:
    """Превью картинок через ueberzugpp справа от дерева."""

    def __init__(self):
        self.on, self.proc = False, None
        self.want = self.shown = None          # (remote, name)
        self.signature = None                  # (size, mtime) из последнего сканирования
        self.since = 0.0
        self.loading, self.failed = set(), set()

    def toggle(self):
        if not self.on and not shutil.which("ueberzugpp"):
            return "нет программы: ueberzugpp"
        self.on = not self.on
        if not self.on:
            self.hide()
            self.want = None
        return "превью: " + ("вкл" if self.on else "выкл")

    def _send(self, **cmd):
        if not self.proc or self.proc.poll() is not None:
            argv = ["ueberzugpp", "layer", "--silent"]
            if PREVIEW_OUT:
                argv += ["-o", PREVIEW_OUT]
            try:   # без new_session: ему нужен tty терминала
                self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE,
                                             stdout=subprocess.DEVNULL,
                                             stderr=subprocess.DEVNULL)
            except OSError:
                self.proc = None
                return False
        try:
            self.proc.stdin.write((json.dumps(cmd) + "\n").encode())
            self.proc.stdin.flush()
            return True
        except (OSError, ValueError):
            self.proc = None
            return False

    def hide(self):
        if self.shown:
            self._send(action="remove", identifier="pv")
        self.shown = None

    def reset(self):
        """Убрать картинку и забыть цель (при выходе из браузера)."""
        self.hide()
        self.want = None
        self.signature = None

    def request(self, item, signature=None):
        if item != self.want or signature != self.signature:
            self.hide()
            if item is not None:
                self.failed.discard(item[0])
            self.want, self.signature = item, signature
            self.since = time.monotonic()

    def pending(self):
        return bool(self.on and self.want and self.want != self.shown
                    and self.want[0] not in self.failed)

    def _fetch(self, remote, dst):
        try:
            fetch_to_cache(remote, dst, FETCH_TIMEOUT)
        except Exception as e:                  # noqa: BLE001
            self.failed.add(remote)
            NOTES.append(f"превью: {e}")
        finally:
            self.loading.discard(remote)

    @staticmethod
    def _duration(src):
        """Длительность в секундах через ffprobe, 0.0 — если узнать не удалось."""
        try:
            p = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", src],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL, timeout=PREVIEW_VIDEO_TIMEOUT)
            return float(p.stdout.decode(errors="replace").strip().splitlines()[0])
        except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
            return 0.0

    @staticmethod
    def _seeks(remote, duration_of):
        """Список позиций для кадра. duration_of() → длительность (0.0 — неизвестна).
        Для картинок перемотки нет (None): -ss на одиночном фото может дать пустой результат."""
        if ext(remote) not in VIDEO_EXT:
            return [None]
        seeks = []
        if PREVIEW_SEEK.endswith("%"):          # процент длительности (50% = середина)
            try:
                frac = min(max(float(PREVIEW_SEEK[:-1]) / 100, 0.0), 0.95)
            except ValueError:
                frac = 0.5
            dur = duration_of()
            seeks.append(f"{dur * frac:.2f}" if dur else "10")
        else:
            seeks.append(PREVIEW_SEEK)
        seeks.append("0")                       # запасной вариант — самое начало
        return list(dict.fromkeys(seeks))

    def _thumb_on_server(self, remote, dst):
        """Имена с #/?: ffmpeg запускается на сервере по обычному локальному пути
        (там эти символы не страшны), а по ssh приезжает только готовый jpg."""
        q = shlex.quote

        def server_duration():
            try:
                out = run("ffprobe -v error -show_entries format=duration "
                          "-of default=noprint_wrappers=1:nokey=1 "
                          f"{q(remote)} 2>/dev/null | head -n 1",
                          timeout=PREVIEW_VIDEO_TIMEOUT)
                return float(out.strip())
            except (RuntimeError, ValueError):
                return 0.0

        vf = "scale='min(960,iw)':-2"
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dst), prefix=".part-", suffix=".jpg")
        os.close(fd)
        err = ""
        try:
            for seek in self._seeks(remote, server_duration):
                ss = f"-ss {q(seek)} " if seek else ""
                cmd = (f"ffmpeg -v error -nostdin {ss}-i {q(remote)} "
                       f"-frames:v 1 -vf {q(vf)} -pix_fmt yuvj420p "
                       "-f image2pipe -c:v mjpeg -")
                with open(tmp, "wb") as f:      # "wb" каждый раз обнуляет файл
                    p = subprocess.run(["ssh", *SSH_OPTS, SSH_HOST, cmd],
                                       stdout=f, stderr=subprocess.PIPE,
                                       stdin=subprocess.DEVNULL,
                                       timeout=PREVIEW_VIDEO_TIMEOUT)
                if p.returncode == 0 and os.path.getsize(tmp):
                    os.replace(tmp, dst)
                    tmp = None
                    return
                lines = p.stderr.decode(errors="replace").strip().splitlines()
                err = (lines[-1] if lines else
                       f"seek {seek or '-'}: код {p.returncode}, кадр {os.path.getsize(tmp)} байт")
            raise RuntimeError(err or "ffmpeg на сервере не дал кадр")
        finally:
            if tmp:
                _unlink(tmp)

    def _thumb(self, remote, dst):
        """Один кадр из видео или изображение через ffmpeg (по sftp или локально) → jpg в кэше.
        Имена с #/? на удалённом хосте обрабатываются ffmpeg-ом на самом сервере."""
        tmp = None
        try:
            if SSH_HOST:                        # все удалённые файлы — ffmpeg на сервере
                self._thumb_on_server(remote, dst)
                return
            src = remote
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dst), prefix=".part-",
                                       suffix=".jpg")
            os.close(fd)
            err = ""
            for seek in self._seeks(remote, lambda: self._duration(src)):
                p = subprocess.run(
                    ["ffmpeg", "-v", "error", "-nostdin",
                     *(["-ss", seek] if seek else []), "-i", src,
                     "-frames:v", "1", "-update", "1",
                     "-vf", "scale='min(960,iw)':-2", "-y", tmp],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                    stdin=subprocess.DEVNULL, timeout=PREVIEW_VIDEO_TIMEOUT)
                if p.returncode == 0 and os.path.getsize(tmp):
                    os.replace(tmp, dst)
                    tmp = None
                    return
                lines = p.stderr.decode(errors="replace").strip().splitlines()
                err = lines[-1] if lines else err
            raise RuntimeError(err or "ffmpeg не дал кадр")
        except FileNotFoundError:
            self.failed.add(remote)
            NOTES.append("превью: нет программы ffmpeg")
        except subprocess.TimeoutExpired:
            self.failed.add(remote)
            NOTES.append(f"превью: ffmpeg не успел за {PREVIEW_VIDEO_TIMEOUT:.0f} с")
        except Exception as e:                  # noqa: BLE001
            self.failed.add(remote)
            NOTES.append(f"превью: {e}")
        finally:
            if tmp:
                _unlink(tmp)
            self.loading.discard(remote)

    def tick(self, w, h):
        if not self.pending() or time.monotonic() - self.since < PREVIEW_DELAY:
            return
        remote, name = self.want
        if SSH_HOST or ext(remote) in VIDEO_EXT:  # удалённые файлы и локальные видео требуют миниатюры
            try:
                d = cache_dir()
            except (OSError, RuntimeError):
                return
            size, mtime = self.signature if self.signature is not None else (None, None)
            local = os.path.join(
                d, THUMB_TAG + cache_name(remote, name, size, mtime) + ".jpg"
            )
            if not (os.path.isfile(local) and os.path.getsize(local)):
                if remote not in self.loading:
                    self.loading.add(remote)
                    threading.Thread(target=self._thumb, args=(remote, local),
                                     daemon=True).start()
                return
        else:
            local = remote
        x = int(w * PREVIEW_FRAC) + 1
        if self._send(action="add", identifier="pv", x=x, y=0,
                      max_width=max(w - x - 1, 1), max_height=max(h - 2, 1), path=local):
            self.shown = self.want

    def close(self):
        self.hide()
        if self.proc:
            try:
                self.proc.stdin.close()
                self.proc.terminate()
            except OSError:
                pass

PV = Preview()

# ---------- распаковка ----------

# ключевое слово из вывода `file -z` → флаг tar для распаковки
