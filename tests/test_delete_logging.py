"""Integration tests for persistent delete operation diagnostics."""

import os
import shlex
import shutil
import time
from pathlib import Path

import pytest

from diskmap_lib import common, operation_log
from diskmap_lib.ops import delete as delete_ops


@pytest.mark.parametrize(
    ("mode", "expected_status", "expected_exit", "source_remains"),
    [
        ("success", "deleted", "0", False),
        ("error", "error", "1", True),
    ],
)
def test_start_delete_logs_each_source_and_stderr(
    tmp_path, monkeypatch, mode, expected_status, expected_exit, source_remains
):
    mount = tmp_path / "mount"
    source = mount / "disk1" / "docs" / "report.txt"
    source.parent.mkdir(parents=True)
    source.write_text("important data")

    monkeypatch.setattr(delete_ops, "MOUNT", str(mount))
    monkeypatch.setattr(common, "MOUNT", str(mount))
    monkeypatch.setattr(delete_ops, "verify_sources_mounted", lambda _sources, **_kwargs: "")
    monkeypatch.setattr(delete_ops, "source_guard_function", lambda: "guard_source() { return 0; }")
    real_rm = shutil.which("rm")
    assert real_rm

    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    rm_stub = bin_dir / "rm"
    rm_stub.write_text(
        "#!/bin/sh\n"
        'if [ "$FAKE_RM_MODE" = "error" ]; then\n'
        "  echo 'rm: simulated permission denied' >&2\n"
        "  exit 1\n"
        "fi\n"
        f"exec {shlex.quote(real_rm)} \"$@\"\n",
        encoding="utf-8",
    )
    rm_stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("FAKE_RM_MODE", mode)

    path = ("docs", "report.txt")
    plan = [(path, "disk1", str(source), False)]
    assert delete_ops.start_delete(plan) == ""

    job = next(item for item in common.JOBS if item.get("kind") == "delete")
    deadline = time.monotonic() + 5
    while job["state"] == "run" and time.monotonic() < deadline:
        time.sleep(0.01)

    assert job["state"] == "done"
    assert source.exists() is source_remains

    log_path = Path(operation_log.LOG_FILE)
    log = log_path.read_text(encoding="utf-8")
    assert "operation: delete" in log
    assert "host: local" in log
    assert str(source) in log
    assert f"status='{expected_status}'" in log
    assert f"process_exit_code: {expected_exit}" in log
    if mode == "error":
        assert "rm: simulated permission denied" in log
