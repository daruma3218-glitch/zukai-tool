"""Small, disposable responses for the progress grid. Originals stay on disk."""
from contextlib import ExitStack, closing
from functools import lru_cache
from io import BytesIO

from PIL import Image, ImageOps

from image_resources import preview_slot
from photo_frame import legacy_crop
from safe_images import open_image


MAX_SIDE = 640
MAX_BYTES = 128 * 1024


def get(path, strip_bands=False):
    try:
        stat = path.stat()
        if not 32 * 1024 < stat.st_size <= 24 * 1024 * 1024:
            return None
        with preview_slot() as available:
            if available:
                return _encode(path, stat.st_size, stat.st_mtime_ns, stat.st_ino, strip_bands)
    except (OSError, ValueError, KeyError, SyntaxError, Image.DecompressionBombError):
        pass  # The normal full-size response is still available.
    return None


@lru_cache(maxsize=48)  # At most 6 MiB of encoded responses, no additional disk writes.
def _encode(path, size, mtime_ns, inode, strip_bands):
    with ExitStack() as stack:
        image = stack.enter_context(closing(open_image(path)))
        if image.width * image.height > 4_000_000 or getattr(image, "is_animated", False):
            return None
        cropped = legacy_crop(image) if strip_bands else None
        if cropped is not None:
            image = stack.enter_context(closing(cropped))
        image.thumbnail((MAX_SIDE, MAX_SIDE), Image.Resampling.LANCZOS)
        ImageOps.exif_transpose(image, in_place=True)
        with BytesIO() as out:
            image.save(out, format="WEBP", quality=85, method=2)
            if out.tell() < size and out.tell() <= MAX_BYTES:
                return out.getvalue()
    return None
