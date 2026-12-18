"""Одиночное и массовое переименование файлов и каталогов."""
from ..common import *
from ..dialogs import confirm_rename, prompt_edit
from .files import edit_names

KEY_RENAME = ("R", "KEY_F(2)")

TOP_MSG = "верхнюю папку переименовывать нельзя"

def name_error(name, old):
    """Почему такое имя не годится, или ''."""
    if not name:
        return "имя не может быть пустым"
    if name == old:
        return "имя не изменилось"
    if "/" in name:
        return "в имени не должно быть «/» — это переименование, а не перенос"
    if name in (".", ".."):
        return "недопустимое имя"
    if any(not c.isprintable() for c in name):
        return "в имени есть невидимые символы"
    return ""


# ---------- массовое переименование через редактор ----------

KEY_BULK = ("B",)

BULK_MAX = 120000        # предел длины одной команды: аргумент exec ограничен 128 КиБ

BULK_EOF = "__diskmap_names__"

def bulk_targets(tree, path, child, ok=None):
    """Строки для B без выделения: содержимое папки под курсором или сам файл."""
    if child is None:
        return [path]
    node = tree
    for part in path:
        node = node[part]
    return [path + (name,) for name, _ in sort_items(node, path)
            if ok is None or ok(path + (name,))]

def bulk_from_lines(paths, lines):
    """Строки из редактора → ([(путь, новое имя)] только изменённые, ошибка)."""
    if len(lines) != len(paths):
        return None, f"строк стало {len(lines)} вместо {len(paths)} — отмена"
    items = []
    for path, line in zip(paths, lines):
        new = line.rstrip("\r")                # редактор мог сохранить с CRLF
        if new != path[-1]:
            items.append((path, new))
    if not items:
        return None, "изменений нет"
    return items, ""

def bulk_errors(items, tree):
    """Проверки до отправки на диски: имена, дубли, занятые имена в дереве."""
    errs, seen, moving = [], set(), {p for p, _ in items}
    for path, new in items:
        if not new.strip():
            errs.append(f"{path[-1]}: пустое имя")
            continue
        err = name_error(new, path[-1])
        if err:
            errs.append(f"{path[-1]}: {err}")
            continue
        key = path[:-1] + (new,)
        if key in seen:
            errs.append(f"{new}: два раза в списке")
        seen.add(key)
        node = tree
        for part in path[:-1]:
            node = node[part]
        if new in node and key not in moving:
            errs.append(f"{new}: уже есть в {'/'.join(path[:-1])}")
    return errs

def bulk_pairs(items, disks):
    """[(src, dst, метка, allow)] по всем дискам + карта меток [(путь, имя, диск)].
    allow=1 — цель занята, но сама уезжает в этом же списке (обмен именами)."""
    srcs = {full_path(p, d) for p, _ in items for d in disks.get(p, ())}
    pairs, labels = [], []
    for path, new in items:
        for disk in sorted(disks.get(path, ())):
            src = full_path(path, disk)
            dst = full_path(path[:-1] + (new,), disk)
            pairs.append((src, dst, str(len(pairs)), "1" if dst in srcs else "0"))
            labels.append((path, new, disk))
    return pairs, labels

def bulk_script(pairs):
    # Переименование в две фазы: сперва временные имена, затем конечные.
    # mv -n может вернуть 0, ничего не переместив; после него проверяем device+inode.
    rows = "".join(f"{src}\t{dst}\t{i}\t{allow}\n"
                   for src, dst, i, allow in pairs)
    lines = [
        "TAB=$(printf '\\t')",
        "move_noclobber() {",
        "    from=$1; to=$2",
        '    [ -e "$from" ] || [ -L "$from" ] || return 1',
        "    before=$(stat -c '%d:%i' -- \"$from\" 2>/dev/null) || return 1",
        '    [ -n "$before" ] || return 1',
        '    mv -nT -- "$from" "$to" 2>/dev/null || return 1',
        "    after=$(stat -c '%d:%i' -- \"$to\" 2>/dev/null) || return 1",
        '    [ "$before" = "$after" ] || return 1',
        '    if [ -e "$from" ] || [ -L "$from" ]; then',
        "        current=$(stat -c '%d:%i' -- \"$from\" 2>/dev/null) || current=",
        '        [ "$current" != "$before" ] || return 1',
        '    fi',
        '    return 0',
        '}',
        "busy=0",
    ]

    def read_rows(body):
        lines.append('while IFS="$TAB" read -r s d i a; do')
        lines.extend(body)
        lines.extend((f"done <<'{BULK_EOF}'", rows.rstrip("\n"), BULK_EOF))

    read_rows([
        '    [ -n "$s" ] || continue',
        '    t="$s.diskmap-$$-$i"',
        '    if [ -e "$t" ] || [ -L "$t" ]; then',
        '        printf \'ERR %s временное имя занято\\n\' "$i"; busy=1; continue',
        '    fi',
        '    if [ "$a" = 0 ] && { [ -e "$d" ] || [ -L "$d" ]; } && ! [ "$s" -ef "$d" ]; then',
        '        printf \'BUSY %s\\n\' "$i"; busy=1',
        '    fi',
    ])
    lines.extend([
        'if [ "$busy" = 0 ]; then',
        '    fail_at=-1',
    ])
    read_rows([
        '        [ -n "$s" ] || continue',
        '        t="$s.diskmap-$$-$i"',
        '        if move_noclobber "$s" "$t"; then',
        '            :',
        '        else',
        '            printf \'ERR %s не удалось безопасно переместить во временное имя\\n\' "$i"',
        '            fail_at="$i"; break',
        '        fi',
    ])
    lines.append('    if [ "$fail_at" -ge 0 ]; then')
    read_rows([
        '            [ -n "$s" ] || continue',
        '            t="$s.diskmap-$$-$i"',
        '            if [ -e "$t" ] || [ -L "$t" ]; then',
        '                if ! move_noclobber "$t" "$s"; then',
        '                    printf \'ERR %s откат не удался; файл сохранён как %s\\n\' "$i" "$t"',
        '                fi',
        '            fi',
    ])
    lines.append('    else')
    read_rows([
        '            [ -n "$s" ] || continue',
        '            t="$s.diskmap-$$-$i"',
        '            if move_noclobber "$t" "$d"; then',
        '                printf \'OK %s\\n\' "$i"',
        '            else',
        '                printf \'ERR %s цель занята или перемещение не удалось\\n\' "$i"',
        '                if ! move_noclobber "$t" "$s"; then',
        '                    printf \'ERR %s откат не удался; файл сохранён как %s\\n\' "$i" "$t"',
        '                fi',
        '            fi',
    ])
    lines.extend(['    fi', 'fi'])
    return "\n".join(lines)

def rekey_many(mapping, changes):
    """Переносит ключи-пути по списку [(old, new)] разом: сначала снимаем все старые,
    потом ставим новые — иначе обмен a↔b затрёт соседа."""
    moved = {}
    for old, new in changes:
        n = len(old)
        for k in list(mapping):
            if k[:n] == old:
                moved[new + k[n:]] = mapping.pop(k)
    mapping.update(moved)

def rekey_paths_many(paths, changes):
    """То же для множества путей (раскрытые каталоги)."""
    out = set()
    for p in paths:
        for old, new in changes:
            n = len(old)
            if p[:n] == old:
                p = new + p[n:]
                break
        out.add(p)
    return out

def move_subtrees(tree, disks, sizes, changes):
    """Переносит несколько узлов одной папки разом (обмен именами безопасен)."""
    node = tree
    for part in changes[0][0][:-1]:
        node = node[part]
    taken = {}
    for old, _ in changes:
        if old[-1] in node:
            taken[old[-1]] = node.pop(old[-1])
    for old, new in changes:
        if old[-1] in taken:
            node[new[-1]] = taken[old[-1]]
    rekey_many(disks, changes)
    rekey_many(sizes, changes)
    rekey_many(TIMES, changes)

def bulk_rename(stdscr, tree, disks, sizes, paths):
    """Правка имён в редакторе для строк из одной папки (файлы и каталоги вперемешку).
    → (сообщение, итог, [(старый путь, новый путь)]); итог: ok / fail / rescan."""
    if not paths:
        return "нечего переименовывать", "fail", []
    conflict = type_conflict_message(paths, "переименование")
    if conflict:
        return conflict, "fail", []
    if any(len(p) < 2 for p in paths):
        return TOP_MSG, "fail", []
    if len({p[:-1] for p in paths}) != 1:
        return "выделены строки из разных папок — B правит имена внутри одной папки", "fail", []
    # в heredoc уходит полный путь, так что табы и переводы строк опасны в любой его части
    usable = [p for p in paths if not any(c in part for part in p for c in "\n\r\t")]
    skipped = len(paths) - len(usable)
    if not usable:
        return "имена с табами/переводами строк в редакторе не правятся", "fail", []
    lines, err = edit_names(stdscr, [p[-1] for p in usable])
    if err:
        return err, "fail", []
    items, err = bulk_from_lines(usable, lines)
    if err:
        return err, "fail", []
    errs = bulk_errors(items, tree)
    if errs:
        text = "; ".join(errs[:3])
        return text + (f"; …ещё {len(errs) - 3}" if len(errs) > 3 else ""), "fail", []
    if not confirm_rename(stdscr, items, disks):
        return "переименование отменено", "fail", []
    return apply_renames(tree, disks, sizes, items, skipped)

def apply_renames(tree, disks, sizes, items, skipped=0):
    """Общий путь для R и B: items [(путь, новое имя)] одной папки → скрипт на дисках →
    правка дерева. → (сообщение, итог, [(старый путь, новый путь)]); итог: ok / fail / rescan."""
    conflict = type_conflict_message(
        (path for path, _new in items), "переименование"
    )
    if conflict:
        return conflict, "fail", []
    pairs, labels = bulk_pairs(items, disks)
    if not pairs:
        return "не найдены диски для этих строк", "fail", []
    script = bulk_script(pairs)
    payload_size = run_payload_size(script, ssh_host=SSH_HOST)
    if payload_size > BULK_MAX:
        return (
            f"слишком много имён для одной команды ({len(items)}, "
            f"{payload_size} байт команды) — правьте частями",
            "fail",
            [],
        )
    try:
        out = run(script)
    except RuntimeError as e:
        # SSH мог оборваться после частичного выполнения удалённого скрипта.
        return f"переименование: {e}", "rescan", []
    done, errs = set(), []
    for line in out.splitlines():
        status, _, rest = line.partition(" ")
        idx, _, text = rest.partition(" ")
        try:
            k = int(idx)
        except ValueError:
            continue
        if not 0 <= k < len(labels):
            continue
        path, new, disk = labels[k]
        if status == "OK":
            done.add(k)
        elif status == "BUSY":
            errs.append(f"{path[-1]} → {new} [{disk}]: имя занято")
        elif status == "ERR":
            hint = clean(text)                 # у mv причина в конце строки
            hint = hint if len(hint) <= 100 else "…" + hint[-99:]
            errs.append(f"{path[-1]} [{disk}]: {hint or 'mv не сработал'}")
    if len(done) == len(pairs):
        changed = [(p, p[:-1] + (n,)) for p, n in items]
        if len(items) == 1:               # диски берём до переноса ключей
            ds = ", ".join(sorted(disks.get(items[0][0], ())))
            note = f"✎ {items[0][1]} [{ds}]"
        else:
            note = f"✎ переименовано: {len(items)}"
        move_subtrees(tree, disks, sizes, changed)
        if skipped:
            note += f" (пропущено {skipped})"
        return note, "ok", changed
    text = "; ".join(errs[:3]) or "переименование не удалось"
    if len(errs) > 3:
        text += f"; …ещё {len(errs) - 3}"
    if done:
        return f"переименовано частично ({len(done)} из {len(pairs)}); {text}", "rescan", []
    return text, "fail", []

def rename_one(tree, disks, sizes, path, new):
    """R: одно имя — тот же путь, что и у B (проверки, двухфазный скрипт, откат)."""
    conflict = type_conflict_message([path], "переименование")
    if conflict:
        return conflict, "fail", []
    if len(path) < 2:
        return TOP_MSG, "fail", []
    if any(c in part for part in path for c in "\n\r\t"):
        return "имена с табами/переводами строк не правятся", "fail", []
    items = [(path, new)]
    errs = bulk_errors(items, tree)
    if errs:
        return errs[0], "fail", []
    return apply_renames(tree, disks, sizes, items)

# ---------- перемещение (rsync на самом сервере) ----------