"""Optional edit-archive receipt on the existing PC heartbeat. No new network requests.

Content comparison and Linux FIDEDUPERANGE never merge paths or link editable files.
For thumbnails only, discard old generated JPEG previews with a verified source PNG.
The maintained copy is render-backup/studio_verified_space.py on the studio PC.
"""
import base64
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import struct
import sys
import threading
import time

PUBLIC = "54ca42f8965c06ba4563f54f33ac2cbc389324e5c3326b324aedf1b58a669cdc"
PURPOSE = "edit-archive-v1"
IDS = {"narration": r"[a-f0-9]{12}", "thumbnail": r"[0-9]{8}-[0-9]{6}-[a-f0-9]{6}",
       "zukai": r"[0-9]{8}_[0-9]{6}(?:_[a-f0-9]{6})?"}
RECENT = 6 * 3600
DAY = 86400
_LOCK = threading.Lock()
_seen = {}


def require(value):
    if not value:
        raise ValueError("archive guard")


def verify(encoded, studio, now):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    require(isinstance(encoded, str) and len(encoded) <= 1400)
    data = base64.b64decode(encoded, validate=True)
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC)).verify(data[:64], data[64:])
    row = json.loads(data[64:])
    require(row["purpose"] == PURPOSE and row["studio"] == studio
            and re.fullmatch(IDS[studio], row["job"]) and re.fullmatch("[A-Za-z0-9]{8}", row["card"])
            and re.fullmatch("[A-Za-z0-9_-]{11}", row["video"])
            and all(re.fullmatch("[a-f0-9]{64}", row[k]) for k in ("contents", "archive"))
            and type(row["published"]) is int and type(row["checked"]) is int
            and 0 < row["published"] <= row["checked"] - 30 * DAY
            and 0 <= now - row["checked"] < RECENT)
    return row


def stamp(path, directory=False):
    st = path.lstat()
    require(stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode))
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_nlink


def checksum(path, canonical=False):
    if canonical:
        data = json.loads(path.read_bytes())
        return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False,
                                         separators=(",", ":")).encode()).hexdigest()
    with path.open("rb") as f:
        digest = hashlib.sha256()
        for part in iter(lambda: f.read(1024*1024), b""):
            digest.update(part)
        return digest.hexdigest()


def scan(studio, root, *, copied=False, cutoff=None):
    """Compare every project file, except regenerable previews and extra recovery copies."""
    stamp(root, True)
    require(re.fullmatch(IDS[studio], root.name))
    rows, stamps, media = {}, {}, {}
    total = 0

    def walk(folder):
        nonlocal total
        for path in folder.iterdir():
            name = path.relative_to(root).as_posix()
            require(len(name) <= 160 and not path.is_symlink())
            if studio == "thumbnail" and name == "images/.previews":
                stamp(path, True)
                continue
            if path.is_dir():
                stamp(path, True)
                if not (copied and studio == "narration" and name == "pending"):
                    walk(path)
                continue
            st = stamp(path)
            if studio == "narration":
                if copied and name in ("meta.json", "chunks_index.json", "script.txt"):
                    continue
                if not copied and re.fullmatch(r"(?:project|chunks/[0-9]{3,5})\.json\.bak", name):
                    continue
                require(re.fullmatch(r"project\.json|export\.(wav|m4a)|chunks/[0-9]{3,5}\.(json|wav)", name))
            total += st[2]
            require(total <= 400_000_000 and len(rows) < 3000)
            require(cutoff is None or st[3] / 1e9 <= cutoff)
            if path.suffix == ".json":
                require(st[2] <= 10_000_000)
            digest = checksum(path, studio == "narration" and path.suffix == ".json")
            require(stamp(path) == st)
            rows[name], stamps[path] = digest, st
            if path.suffix.lower() in (".wav", ".m4a", ".png", ".jpg", ".webp") and st[2] >= 4096:
                media.setdefault(digest, []).append(path)
    walk(root)
    meta = root / ("project.json" if studio == "narration" else "job.json")
    require(meta in stamps)
    doc = json.loads(meta.read_bytes())
    if studio == "narration":
        require(doc["id"] == root.name and doc["status"] == "complete" and not doc.get("export_error"))
        parts = [p for p in stamps if p.parent == root / "chunks" and p.suffix == ".json"]
        require(len(parts) == doc["chunk_count"] > 0)
        for path in parts:
            chunk = json.loads(path.read_bytes())
            require(chunk["id"] == path.stem and chunk["status"] == "approved"
                    and not chunk.get("has_alt_take") and path.with_suffix(".wav") in stamps)
    elif studio == "thumbnail":
        require(doc["id"] == root.name and doc["state"] == "done" and doc["images"])
        for key in ("suggestion_work", "review_work", "edit"):
            require((doc.get(key) or {}).get("state") not in ("queued", "running"))
    else:
        require(doc["status"] == "completed" and "manifest.json" in rows)
    require(all(stamp(path) == st for path, st in stamps.items()))
    value = hashlib.sha256(json.dumps(rows, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return value, media, stamps


def share(source, target, stamps):
    """Only a filesystem supporting atomic equality comparison can share these blocks."""
    if sys.platform != "linux":
        return 0
    import fcntl
    a, b = stamps[source], stamps[target]
    length = a[2] // 4096 * 4096
    if not length or a[:2] == b[:2] or a[0] != b[0] or a[2] != b[2]:
        return 0
    try:
        if stamp(source) != a or stamp(target) != b:
            return 0
        with source.open("rb") as src, target.open("r+b") as dest:
            if (os.fstat(src.fileno()).st_ino != a[1] or os.fstat(dest.fileno()).st_ino != b[1]
                    or stamp(source) != a or stamp(target) != b):
                return 0
            buf = bytearray(struct.pack("=QQHHIqQQiI", 0, length, 1, 0, 0, dest.fileno(), 0, 0, 0, 0))
            fcntl.ioctl(src.fileno(), 0xC0189436, buf, True)
            count, status = struct.unpack_from("=Qi", buf, 40)
            return count if status == 0 else 0
    except OSError:
        return 0


def previews(root, stamps, now):
    folder = root / "images" / ".previews"
    if not folder.exists():
        return 0
    stamp(folder, True)
    removed = 0
    for src, old in stamps.items():
        if src.parent != root / "images" or src.suffix != ".png":
            continue
        for width in (480, 1280):
            path = folder / f"{src.stem}_w{width}.jpg"
            if not path.exists():
                continue
            st = stamp(path)
            if st[4] != 1 or st[3] / 1e9 > now - 30 * DAY:
                continue
            # These exact cache names are regenerated by image_preview.preview_path.
            from PIL import Image
            with Image.open(src) as image:
                require(image.format == "PNG")
                image.verify()
            with Image.open(path) as image:
                require(image.format == "JPEG" and image.width <= width)
            stamp(folder, True)
            if stamp(src) == old and stamp(path) == st and stamp(root / "job.json") == stamps[root / "job.json"]:
                path.unlink()
                removed += 1
    return removed


def apply(encoded, studio, base, now):
    data = verify(encoded, studio, now)
    stamp(base, True)
    root = base / data["job"]
    digest, media, stamps = scan(studio, root, cutoff=now - DAY)
    require(digest == data["contents"])
    shared = sum(share(paths[0], other, stamps) for paths in media.values() for other in paths[1:])
    removed = previews(root, stamps, now) if studio == "thumbnail" else 0
    return shared, removed


def offer(heartbeat, studio, base):
    """Never delay a studio request or retry repeatedly on an unsupported disk."""
    try:
        packet = heartbeat.get("edit_archive", {}).get(studio)
        if (not packet or not isinstance(packet, str) or len(packet) > 1400
                or not 0 <= time.time() - heartbeat["ts"] < 60):
            return
        with _LOCK:
            if packet in _seen or any(v > time.time()-300 for v in _seen.values()):
                return
            _seen.update({packet: time.time()})
            for key in list(_seen):
                if _seen[key] < time.time()-RECENT:
                    _seen.pop(key, None)

        def run():
            try:
                shared, removed = apply(packet, studio, Path(base), time.time())
                logging.info("studio edit archive %s compared range bytes=%d previews=%d", studio, shared, removed)
            except Exception:
                logging.info("studio edit archive %s deferred", studio)
        threading.Thread(target=run, name="edit-archive", daemon=True).start()
    except Exception:
        pass
