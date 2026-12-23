"""Bound image memory across jobs, map rendering and edits in one worker.

The production service has one Gunicorn worker. Per-job asyncio semaphores
alone do not bound the total when multiple jobs/edits run together.
"""
from contextlib import contextmanager
import errno
import functools
import inspect
import gc
import os
import sys
import threading


def _configured_limit():
    try:
        return max(1, min(int(os.environ.get("ZUKAI_IMAGE_TASK_LIMIT", "2")), 8))
    except ValueError:
        return 2


class SaveFailed(OSError):
    """届いた画像を保存先に書けなかった（空きが無いなど）。

    画像AIの失敗ではないので、頼み直しても同じ。1枚の失敗と数えずに回ごと止める（2026-12-24）。
    以前は通信の失敗と同じに扱い、同じ絵を3回ずつ頼んで1枚も残らないまま「完了」になった。
    """

    @classmethod
    def of(cls, exc):
        if exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}:
            return cls("保存先の空きが足りず、画像を保存できませんでした。管理者に連絡してください。")
        return cls(f"画像を保存先に書けませんでした。管理者に連絡してください。（{exc}）")


IMAGE_TASK_LIMIT = _configured_limit()
_slots = threading.BoundedSemaphore(IMAGE_TASK_LIMIT)
# Keep the two remote requests, but read/decode only one large edit response at
# a time. An unread streaming response does not retain a full base64 body.
_edit_pixels = threading.BoundedSemaphore(1)
_preview = threading.BoundedSemaphore(1)


@contextmanager
def preview_slot():
    """Serialize list thumbnails. Never wait behind an in-flight generation request."""
    if not _preview.acquire(timeout=2.0):
        yield False
        return
    try:
        available = _slots.acquire(blocking=False)
        try:
            yield available
        finally:
            if available:
                _slots.release()
    finally:
        _preview.release()


def release_unused_memory():
    """Collect SDK/HTTP cycles and return freed native buffers on Render Linux."""
    try:
        gc.collect()
        if sys.platform.startswith("linux"):
            import ctypes
            ctypes.CDLL(None).malloc_trim(0)
    except (AttributeError, OSError):
        pass  # Non-glibc/local platforms still get Python garbage collection.


def edit_pixels(function):
    """Serialize edit preparation/response decoding, without serializing HTTP."""
    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        with _edit_pixels:
            try:
                return function(*args, **kwargs)
            finally:
                # function's locals have gone before collecting/returning pages.
                release_unused_memory()
    return wrapped


@contextmanager
def image_task(cancel_check=None):
    while True:
        if cancel_check:
            cancel_check()
        if _slots.acquire(timeout=0.2):
            break
    try:
        if cancel_check:
            cancel_check()
        yield
    finally:
        try:
            release_unused_memory()
        finally:
            _slots.release()


@contextmanager
def _held_slot():
    try:
        yield
    finally:
        try:
            release_unused_memory()
        finally:
            _slots.release()


def image_task_now():
    """画像の枠がすぐ取れれば、with で使える枠を返す。ふさがっていれば待たずに None。

    生成中は枠が何分も空かない。画面からの短い操作（左右反転）が、返事を持ったまま待ち続けないように使う。
    """
    return _held_slot() if _slots.acquire(blocking=False) else None


def limited_image_task(function):
    """Acquire before requesting/decoding bytes; release even on failure/cancel."""
    parameters = list(inspect.signature(function).parameters)
    cancel_index = parameters.index("cancel_check") if "cancel_check" in parameters else None

    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        check = kwargs.get("cancel_check")
        if check is None and cancel_index is not None and len(args) > cancel_index:
            check = args[cancel_index]
        with image_task(check):
            return function(*args, **kwargs)
    return wrapped
