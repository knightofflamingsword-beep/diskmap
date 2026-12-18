"""Получение, построение, сортировка и фильтрация дерева файлов."""
from .common import *

def get_items():
    out = run(f"find {pattern()} -mindepth 1 -maxdepth 1 -printf '%f\\0'")
    return sorted({n for n in out.split("\0") if n and n not in EXCLUDE})


def get_mounted_disks():
    """Имена реальных точек монтирования непосредственно внутри MOUNT."""
    command = (
        f"find {shlex.quote(MOUNT)} -mindepth 1 -maxdepth 1 -type d "
        "-exec sh -c 'for p do if mountpoint -q -- \"$p\"; then basename -z -- \"$p\"; fi; done' "
        "sh {} +"
    )
    out = run(command)
    return sorted({name for name in out.split("\0") if name and name not in EXCLUDE})


def ensure(root, parts):
    node = root
    for part in parts:
        child = node.get(part)
        if not isinstance(child, dict):
            child = node[part] = {}
        node = child
    return node

def to_ts(s):
    """Метка времени из вывода find; пусто/мусор/отрицательное — 0.0."""
    try:
        return max(float(s), 0.0)
    except ValueError:
        return 0.0

def build_tree(names):
    root, disks, files, file_sizes = {}, {}, {}, {}
    TYPE_CONFLICTS.clear()
    TIMES.clear()

    mounted_disks = get_mounted_disks()
    nested_by_disk = {}
    for disk in mounted_disks:
        disk_root = posixpath.join(MOUNT, disk)
        try:
            mount_data = json.loads(run(
                f"findmnt --json --submounts --target {shlex.quote(disk_root)} --output TARGET"
            ))
            targets = []

            def collect_mount_targets(entries):
                for entry in entries or ():
                    target = entry.get("target")
                    if isinstance(target, str):
                        targets.append(target)
                    collect_mount_targets(entry.get("children", ()))

            collect_mount_targets(mount_data.get("filesystems", ()))
        except (RuntimeError, ValueError, TypeError) as exc:
            raise RuntimeError(
                f"{disk}: не удалось проверить вложенные точки монтирования: {exc}"
            )
        if disk_root not in targets:
            raise RuntimeError(f"{disk}: диск больше не смонтирован в {disk_root}")
        nested_by_disk[disk] = [
            target for target in targets
            if target != disk_root and target.startswith(disk_root.rstrip("/") + "/")
        ]

    for name in names:
        commands = []
        for disk in mounted_disks:
            disk_root = posixpath.join(MOUNT, disk)
            start_path = posixpath.join(disk_root, name)
            nested_mounts = nested_by_disk[disk]
            # If the category root itself is a nested mount, omit it entirely.
            if any(
                start_path == target or start_path.startswith(target.rstrip("/") + "/")
                for target in nested_mounts
            ):
                continue
            descendants = [
                target for target in nested_mounts
                if target.startswith(start_path.rstrip("/") + "/")
            ]
            prune = ""
            if descendants:
                predicates = " -o ".join(
                    f"-path {shlex.quote(target)}" for target in descendants
                )
                prune = f"\\( {predicates} \\) -prune -o "
            q_start = shlex.quote(start_path)
            commands.append(
                f"if [ -e {q_start} ] || [ -L {q_start} ]; then "
                f"find {q_start} -xdev {prune}-printf '%y%s %T@ %B@\\0%p\\0'; fi"
            )
        if not commands:
            continue
        out = run("set -e\n" + "\n".join(commands)).split("\0")
        for kind_size, path in zip(out[0::2], out[1::2]):
            if len(kind_size) < 2 or not path:
                continue
            kind = kind_size[0]
            raw_size, _, rest = kind_size[1:].partition(" ")
            mt_s, _, bt_s = rest.partition(" ")
            try:
                size = int(raw_size)
            except ValueError:
                size = 0
            rel = path[len(MOUNT) + 1:].split("/")
            disk, parts = rel[0], tuple(rel[1:])
            if not parts:
                continue
            mt, bt = to_ts(mt_s), to_ts(bt_s)
            if bt <= 0:
                bt = mt
            old = TIMES.get(parts)
            if old:
                mt = max(mt, old[0])
                bt = min(bt, old[1]) if old[1] > 0 and bt > 0 else max(bt, old[1])
            TIMES[parts] = (mt, bt)
            if kind == "d":
                ensure(root, parts)
            else:
                ensure(root, parts[:-1]).setdefault(parts[-1], None)
                files.setdefault(parts, set()).add(disk)
                file_sizes[parts] = max(file_sizes.get(parts, 0), size)
            disks.setdefault(parts, set()).add(disk)

    # Размер каталога — сумма размеров уникальных файлов внутри него.
    sizes = {}
    for parts, size in file_sizes.items():
        for depth in range(1, len(parts) + 1):
            parent = parts[:depth]
            sizes[parent] = sizes.get(parent, 0) + size

    # Источник файловой системы для каждого диска (findmnt — там, где диски смонтированы).
    devices = {}
    for disk in sorted({d for ds in disks.values() for d in ds}):
        out = run(f"findmnt --noheadings --raw --target {shlex.quote(f'{MOUNT}/{disk}')} "
                  "--output SOURCE 2>/dev/null").strip()
        devices[disk] = out.splitlines()[0].strip() if out else "?"

    # Каталог отображается вместо одноимённого файла, но операции с путём запрещаем.
    for parts, file_disks in files.items():
        node = root
        for part in parts:
            node = node.get(part) if isinstance(node, dict) else None
        if isinstance(node, dict):
            directory_disks = set(disks.get(parts, ())) - set(file_disks)
            TYPE_CONFLICTS[parts] = {
                "files": set(file_disks),
                "directories": directory_disks,
            }
            NOTES.append(
                f"{'/'.join(parts)}: файл ({', '.join(sorted(file_disks))}) скрыт каталогом"
            )
    return root, disks, sizes, devices


# ---------- сортировка ----------

def sort_items(node, path=()):
    """Элементы узла в текущем порядке; папки всегда выше файлов."""
    items = sorted(node.items(), key=lambda kv: kv[0].lower())
    if SORT["mode"] == "name":
        if SORT["rev"]:
            items.reverse()
    else:
        i = 0 if SORT["mode"] == "mtime" else 1
        # по умолчанию новые сверху; sort стабильный — равные остаются по имени
        items.sort(key=lambda kv: TIMES.get(path + (kv[0],), (0, 0))[i],
                   reverse=not SORT["rev"])
    items.sort(key=lambda kv: kv[1] is None)      # стабильно: папки вперёд
    return items

def sort_label():
    if SORT["mode"] == "name":
        d = "Я→А" if SORT["rev"] else "А→Я"
    else:
        d = "старые сверху" if SORT["rev"] else "новые сверху"
    return f"сортировка: {SORT_LABEL[SORT['mode']]} ({d})"

def fmt_date(path):
    ts = TIMES.get(path, (0, 0))[0 if SORT["mode"] == "mtime" else 1]
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts > 0 else "—"

def all_paths(node, path=()):
    for name, child in sort_items(node, path):
        p = path + (name,)
        yield p
        if isinstance(child, dict):
            yield from all_paths(child, p)

def make_filter(matches):
    hit = set(matches)
    anc = {p[:i] for p in matches for i in range(1, len(p))}

    def ok(p):
        return p in anc or p in hit or any(p[:i] in hit for i in range(1, len(p)))

    return ok, anc

def flatten(node, expanded, ok=None, path=(), prefix="", top=True):
    rows = []
    items = [kv for kv in sort_items(node, path)
             if ok is None or ok(path + (kv[0],))]
    for i, (name, child) in enumerate(items):
        last = i == len(items) - 1
        p = path + (name,)
        conn = "" if top else ("\\__ " if last else "|__ ")
        rows.append((p, prefix + conn, name, child))
        if isinstance(child, dict) and p in expanded:
            ext_ = "" if top else ("    " if last else "|   ")
            rows += flatten(child, expanded, ok, p, prefix + ext_, False)
    return rows

def next_match(matches, pos, cur_path, step):
    if not matches:
        return None
    here = pos.get(cur_path, -1)
    if step > 0:
        for p in matches:
            if pos[p] > here:
                return p
        return matches[0]
    for p in reversed(matches):
        if pos[p] < here:
            return p
    return matches[-1]

# ---------- экраны ----------
