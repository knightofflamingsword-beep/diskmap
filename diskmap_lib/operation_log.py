"""Persistent, bounded diagnostic log for move and delete operations."""
from datetime import datetime
import os
import shutil
import stat
import threading

from .config import LOG_FILE

_LOCK = threading.Lock()
MAX_LOG_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3


def _rotate(path):
    """Rotate the current log before a new operation if it has grown too large."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        raise OSError(f"небезопасный файл журнала: {path}")
    if st.st_size < MAX_LOG_BYTES:
        return

    for index in range(BACKUP_COUNT, 0, -1):
        source = path if index == 1 else f"{path}.{index - 1}"
        target = f"{path}.{index}"
        if os.path.lexists(source):
            if os.path.lexists(target):
                os.unlink(target)
            os.replace(source, target)


def append_operation_log(
    operation,
    plan,
    host,
    started_at,
    return_code,
    elapsed,
    *,
    destination=None,
    actions=None,
    fast=0,
    left=None,
    cancelled=False,
    stderr_path=None,
    error_hint="",
    launch_error="",
    log_path=None,
):
    """Append one completed operation, its per-item results and complete stderr."""
    path = LOG_FILE if log_path is None else log_path
    if not path:
        return None

    path = os.path.abspath(os.path.expanduser(os.fspath(path)))
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    parent_stat = os.lstat(parent)
    if not stat.S_ISDIR(parent_stat.st_mode) or parent_stat.st_uid != os.getuid():
        raise OSError(f"небезопасный каталог журнала: {parent}")

    action_statuses = {item.get("status") for item in (actions or [])}
    if launch_error:
        result = "launch-error"
    elif cancelled:
        result = "cancelled"
    elif return_code != 0 or "error" in action_statuses:
        result = "error"
    elif left:
        result = "partial"
    elif "interrupted" in action_statuses or "not-started" in action_statuses:
        result = "partial"
    elif error_hint:
        result = "warning"
    else:
        result = "success"

    started = datetime.fromtimestamp(started_at).astimezone().isoformat(timespec="seconds")
    lines = [
        "",
        "=" * 78,
        f"started: {started}",
        f"operation: {operation}",
        f"host: {host or 'local'}",
    ]
    if destination is not None:
        lines.append(f"destination: {destination!r}")
    lines.append("sources:")
    for _tree_path, disk, source, is_dir in plan:
        kind = "directory" if is_dir else "file"
        lines.append(f"  - disk={disk!r} type={kind} path={source!r}")

    if actions is not None:
        lines.append("actions:")
        if actions:
            for action in actions:
                details = " ".join(
                    f"{key}={value!r}" for key, value in action.items()
                )
                lines.append(f"  - {details}")
        else:
            lines.append("  (no item-level results captured)")

    lines.append("stderr:")
    with _LOCK:
        _rotate(path)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            file_stat = os.fstat(fd)
            if not stat.S_ISREG(file_stat.st_mode) or file_stat.st_uid != os.getuid():
                raise OSError(f"небезопасный файл журнала: {path}")
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "ab") as log:
                fd = -1
                log.write(("\n".join(lines) + "\n").encode("utf-8", "backslashreplace"))
                if stderr_path:
                    try:
                        with open(stderr_path, "rb") as err:
                            if os.fstat(err.fileno()).st_size:
                                shutil.copyfileobj(err, log, length=64 * 1024)
                            else:
                                log.write(b"(stderr empty)\n")
                    except OSError as exc:
                        log.write(f"(stderr unavailable: {exc})\n".encode(
                            "utf-8", "backslashreplace"
                        ))
                else:
                    log.write(b"(stderr was not captured)\n")
                summary = [
                    "",
                    f"result: {result}",
                    f"process_exit_code: {return_code if return_code is not None else 'not-started'}",
                    f"duration_seconds: {elapsed:.3f}",
                    f"same-filesystem_moves: {fast}",
                    f"remaining_files_reported_by_rsync: {left if left is not None else 'unknown'}",
                    f"cancelled: {str(bool(cancelled)).lower()}",
                ]
                if error_hint:
                    summary.append(f"error_hint: {error_hint}")
                if launch_error:
                    summary.append(f"launch_error: {launch_error}")
                log.write(("\n".join(summary) + "\n").encode(
                    "utf-8", "backslashreplace"
                ))
                log.flush()
                os.fsync(log.fileno())
        finally:
            if fd >= 0:
                os.close(fd)

    return path


def append_move_log(
    plan,
    destination,
    host,
    started_at,
    return_code,
    elapsed,
    *,
    fast=0,
    left=None,
    cancelled=False,
    stderr_path=None,
    error_hint="",
    launch_error="",
    actions=None,
    log_path=None,
):
    """Backward-compatible move logger wrapper."""
    return append_operation_log(
        "move",
        plan,
        host,
        started_at,
        return_code,
        elapsed,
        destination=destination,
        actions=actions,
        fast=fast,
        left=left,
        cancelled=cancelled,
        stderr_path=stderr_path,
        error_hint=error_hint,
        launch_error=launch_error,
        log_path=log_path,
    )


def append_delete_log(
    plan,
    host,
    started_at,
    return_code,
    elapsed,
    *,
    actions=None,
    cancelled=False,
    stderr_path=None,
    error_hint="",
    launch_error="",
    log_path=None,
):
    """Append deletion details to the same journal used by move operations."""
    return append_operation_log(
        "delete",
        plan,
        host,
        started_at,
        return_code,
        elapsed,
        actions=actions,
        cancelled=cancelled,
        stderr_path=stderr_path,
        error_hint=error_hint,
        launch_error=launch_error,
        log_path=log_path,
    )
