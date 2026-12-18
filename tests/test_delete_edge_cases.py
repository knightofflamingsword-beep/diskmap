"""Delete worker and shell-script edge cases."""

import os
import shlex
import signal
import shutil
import subprocess
import time

from diskmap_lib import common
from diskmap_lib.ops import delete as delete_ops


def test_delete_script_continues_after_missing_source_and_reports_statuses(tmp_path):
    first = tmp_path / "vanished.txt"
    second = tmp_path / "present.txt"
    second.write_text("keep? no, delete")
    script = delete_ops.delete_script([str(first), str(second)])

    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0
    assert "MISS 0" in result.stdout
    assert "OK 1" in result.stdout
    assert not second.exists()


def test_delete_script_continues_after_one_source_error(tmp_path, monkeypatch):
    real_rm = shutil.which("rm")
    assert real_rm
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "rm"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$4" in *fail.txt) echo "simulated permission denied" >&2; exit 1;; esac\n'
        f"exec {shlex.quote(real_rm)} \"$@\"\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

    failed = tmp_path / "fail.txt"
    succeeded = tmp_path / "succeed.txt"
    failed.write_text("must remain")
    succeeded.write_text("must be removed")
    script = delete_ops.delete_script([str(failed), str(succeeded)])

    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 1
    assert "ERR 0" in result.stdout
    assert "OK 1" in result.stdout
    assert "simulated permission denied" in result.stderr
    assert failed.exists()
    assert not succeeded.exists()


def test_delete_interruption_between_sources_does_not_start_next_removal(tmp_path):
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first")
    second.write_text("second")
    marker = tmp_path / "first-removed"
    real_rm = shutil.which("rm")
    assert real_rm

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "rm"
    stub.write_text(
        "#!/bin/sh\n"
        f"exec_rm={shlex.quote(real_rm)}\n"
        '"$exec_rm" "$@" || exit $?\n'
        f": > {shlex.quote(str(marker))}\n"
        'kill -STOP "$PPID"\n',
        encoding="utf-8",
    )
    stub.chmod(0o755)
    env = os.environ.copy()
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    script = delete_ops.delete_script([str(first), str(second)])
    proc = subprocess.Popen(
        ["sh", "-c", script], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=env, start_new_session=True,
    )

    deadline = time.monotonic() + 5
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), "first removal did not reach the interruption point"

    os.killpg(proc.pid, signal.SIGTERM)
    os.killpg(proc.pid, signal.SIGCONT)  # resume the shell so the pending TERM is delivered
    stdout, _stderr = proc.communicate(timeout=5)

    assert not first.exists()
    assert second.exists()
    assert "OK 1" not in stdout

def test_delete_script_handles_source_disappearing_after_existence_check(
    tmp_path, monkeypatch
):
    real_rm = shutil.which("rm")
    assert real_rm
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stub = bin_dir / "rm"
    stub.write_text(
        "#!/bin/sh\n"
        'case "$4" in *race.txt) ' + shlex.quote(real_rm) + ' -f -- "$4";; esac\n'
        f"exec {shlex.quote(real_rm)} \"$@\"\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))

    raced = tmp_path / "race.txt"
    later = tmp_path / "later.txt"
    raced.write_text("removed by another actor after the existence check")
    later.write_text("still selected")
    script = delete_ops.delete_script([str(raced), str(later)])

    result = subprocess.run(
        ["sh", "-c", script], capture_output=True, text=True, check=False
    )

    assert result.returncode == 0
    assert "OK 0" in result.stdout
    assert "OK 1" in result.stdout
    assert not raced.exists()
    assert not later.exists()
