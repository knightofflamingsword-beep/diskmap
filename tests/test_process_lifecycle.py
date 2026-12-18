"""Regression tests for background media process lifecycle."""

import os
import signal
import threading
import time

from diskmap_lib import common, media


def test_fetch_to_cache_cancels_active_ssh_process(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    cache_dir = tmp_path / "cache"
    bin_dir.mkdir()
    cache_dir.mkdir()
    marker = tmp_path / "ssh-started"
    ssh = bin_dir / "ssh"
    ssh.write_text(
        "#!/bin/sh\n"
        f": > {str(marker)!r}\n"
        "exec sleep 30\n",
        encoding="utf-8",
    )
    ssh.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(common, "SSH_HOST", "test-host")

    destination = cache_dir / "download.bin"
    cancelled = threading.Event()
    errors = []

    def download():
        try:
            common.fetch_to_cache(
                "/remote/file.bin",
                str(destination),
                timeout=20,
                cancelled=cancelled.is_set,
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=download)
    worker.start()

    deadline = time.monotonic() + 3
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), "fake SSH process did not start"

    cancelled.set()
    worker.join(timeout=3)

    assert not worker.is_alive(), "download kept running after cancellation"
    assert len(errors) == 1 and isinstance(errors[0], InterruptedError)
    assert not destination.exists()
    assert list(cache_dir.glob(".part-*")) == []


def test_view_many_passes_cancellation_to_current_download(tmp_path, monkeypatch):
    started = threading.Event()
    observed_cancel = threading.Event()

    class Window:
        last_timeout = None

        def timeout(self, value):
            self.last_timeout = value

        def erase(self):
            pass

        def refresh(self):
            pass

        def getch(self):
            assert started.wait(2), "download did not start"
            return 27

    def fake_fetch(remote, dst, timeout, cancelled=None):
        started.set()
        # Остаёмся внутри «скачивания», пока UI не передаст отмену.
        # Так тест не зависит от планирования потоков на медленном CI runner.
        deadline = time.monotonic() + 3
        while cancelled is not None and not cancelled():
            if time.monotonic() >= deadline:
                raise AssertionError("view_many did not cancel the active download")
            time.sleep(0.01)
        observed_cancel.set()
        raise InterruptedError("загрузка отменена")

    window = Window()
    monkeypatch.setattr(media, "SSH_HOST", "test-host")
    monkeypatch.setattr(media, "cache_dir", lambda: str(tmp_path))
    monkeypatch.setattr(media, "add_line", lambda *args, **kwargs: None)
    monkeypatch.setattr(media, "fetch_to_cache", fake_fetch)

    result = media.view_many(
        window,
        [("/mnt/disk/image?.jpg", "image?.jpg", "disk")],
    )

    assert result.startswith("показ отменён")
    assert observed_cancel.wait(1), "in-flight download did not receive cancellation"
    assert window.last_timeout == -1


def test_image_viewer_is_registered_for_stop(monkeypatch):
    class FakeProcess:
        def poll(self):
            return None

    process = FakeProcess()
    signaled = []
    monkeypatch.setattr(media, "start", lambda *args, **kwargs: (process, ""))
    monkeypatch.setattr(media, "reap", lambda procs: None)
    monkeypatch.setattr(common, "_signal", lambda proc, sig: signaled.append((proc, sig)))
    monkeypatch.setattr(common, "_kill_wait", lambda procs: None)

    message = media.launch_viewer(["/tmp/image.jpg"], "viewer started")

    assert message == "viewer started"
    assert process in common.PLAYING
    assert common.stop_playback() == 1
    assert signaled == [(process, signal.SIGTERM)]
    assert process not in common.PLAYING
