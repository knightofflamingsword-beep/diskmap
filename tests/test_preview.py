"""Regression tests for local video thumbnail previews."""

import time

from diskmap_lib import media


def test_preview_generates_cached_thumbnail_for_local_video(tmp_path, monkeypatch):
    remote = str(tmp_path / "movie.mkv")
    name = "movie.mkv"
    preview = media.Preview()
    preview.on = True
    preview.request((remote, name))
    preview.since = time.monotonic() - media.PREVIEW_DELAY - 1

    monkeypatch.setattr(media, "cache_dir", lambda: str(tmp_path))
    started = {}

    class CapturedThread:
        def __init__(self, target, args=(), daemon=None):
            started["target"] = target
            started["args"] = args
            started["daemon"] = daemon

        def start(self):
            started["started"] = True

    monkeypatch.setattr(media.threading, "Thread", CapturedThread)

    preview.tick(120, 40)

    expected = tmp_path / (
        media.THUMB_TAG + media.cache_name(remote, name) + ".jpg"
    )
    assert started["started"] is True
    assert started["target"] == preview._thumb
    assert started["args"] == (remote, str(expected))
    assert started["daemon"] is True
    assert remote in preview.loading
    assert preview.shown is None


def test_preview_keeps_local_image_direct_without_thumbnail_cache(monkeypatch, tmp_path):
    image_path = str(tmp_path / "cover.jpg")
    preview = media.Preview()
    preview.on = True
    preview.request((image_path, "cover.jpg"))
    preview.since = time.monotonic() - media.PREVIEW_DELAY - 1

    sent = {}
    monkeypatch.setattr(media, "cache_dir", lambda: (_ for _ in ()).throw(
        AssertionError("local images should not need a thumbnail cache")
    ))
    monkeypatch.setattr(preview, "_send", lambda **cmd: sent.update(cmd) or True)

    preview.tick(120, 40)

    assert sent["path"] == image_path
    assert preview.shown == (image_path, "cover.jpg")



def test_preview_uses_scanned_file_signature_in_thumbnail_cache_key(tmp_path, monkeypatch):
    remote = str(tmp_path / "movie.mkv")
    name = "movie.mkv"
    signature = (1234, 1_800_000_000.5)
    preview = media.Preview()
    preview.on = True
    preview.request((remote, name), signature)
    preview.since = time.monotonic() - media.PREVIEW_DELAY - 1

    monkeypatch.setattr(media, "cache_dir", lambda: str(tmp_path))
    started = {}

    class CapturedThread:
        def __init__(self, target, args=(), daemon=None):
            started["args"] = args

        def start(self):
            started["started"] = True

    monkeypatch.setattr(media.threading, "Thread", CapturedThread)
    preview.tick(120, 40)

    expected = tmp_path / (
        media.THUMB_TAG + media.cache_name(remote, name, *signature) + ".jpg"
    )
    assert started["started"] is True
    assert started["args"] == (remote, str(expected))