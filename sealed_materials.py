"""Internal-only, append-only store. The main diagram app never reads this directory.
No public route. No keys to decrypt materials here. Objects are SHA256 of ciphertext.
"""
import base64
import hashlib
import ipaddress
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import threading
import time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

PUBLIC = "463b5056de29d576274ed5d39d2beef3aa320bec6c696862204e64db7e5ff282"
PORT = 16483
# The diagram studio comes first. Space freed by the daily cleanup of published images
# must stay available for new diagrams, so copies wait at the sender until there is this
# much room (2026-12-24, was 2.5 GB).
RESERVE = 4_500_000_000
CAP = 2_000_000_000
MAX = 8 * 1024 * 1024 + 64
NAME = re.compile(r"[0-9a-f]{64}")


def sync_parent(folder):
    if os.name == "posix":
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class Storage:
    # One serving process and one sequential internal receiver. Never queue
    # material data in the request threads of the diagram service.
    def __init__(self, root, read_only, public):
        self.home = Path(root) / ".sealed-materials"
        self.read_only = read_only
        self.verifier = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public))
        self.used = self.files = 0
        if self.home.is_symlink() or read_only():
            raise ValueError()
        self.home.mkdir(mode=0o700, exist_ok=True)
        for path in self.home.iterdir():
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode):
                raise ValueError()
            self.used += max(st.st_size, getattr(st, "st_blocks", 0) * 512) + 4096
            self.files += 1

    def space(self):
        fs = shutil.disk_usage(self.home)
        # Leave the larger of 25% or RESERVE untouched, plus a 128 MB write cushion.
        reserve = max(fs.total // 4, RESERVE) + 128_000_000
        available = max(0, min(CAP - self.used, fs.free - reserve))
        if self.read_only() or self.home.is_symlink() or self.files >= 24_000:
            available = 0
        return dict(free=fs.free, reserve=reserve, used=self.used, available=available)

    def check(self, method, name, stamp, size, signature):
        if (method not in ("GET", "PUT", "POST") or not (NAME.fullmatch(name) or name == "space")
                or not re.fullmatch("[0-9]{10}", stamp) or abs(time.time() - int(stamp)) > 90
                or (method == "POST" and (name == "space" or not 64 <= size <= 1400))
                or (method == "GET" and size) or (method == "PUT" and
                    (not 32 <= size <= MAX or name == "space"))):
            raise ValueError()
        self.verifier.verify(base64.b64decode(signature, validate=True),
                             f"v1 {method} {name} {stamp} {size}".encode())

    def get(self, name):
        if name == "space":
            return json.dumps(self.space()).encode()
        path = self.home / name
        st = path.lstat()
        if self.home.is_symlink() or not stat.S_ISREG(st.st_mode) or not 32 <= st.st_size <= MAX:
            raise ValueError()
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != name:
            raise ValueError()
        return data

    def put(self, name, data):
        if (not NAME.fullmatch(name) or not 32 <= len(data) <= MAX or not data.startswith(b"SMV1")
                or hashlib.sha256(data).hexdigest() != name or self.read_only() or self.home.is_symlink()):
            raise ValueError()
        path = self.home / name
        if path.exists():
            return 200 if self.get(name) == data else 409
        need = len(data) + 8192
        if need > self.space()["available"]:
            return 507
        with tempfile.NamedTemporaryFile(dir=self.home, delete=False) as f:
            tmp = Path(f.name)
        try:
            with tmp.open("wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if tmp.read_bytes() != data or self.read_only():
                raise ValueError()
            current = self.space()
            if current["free"] < current["reserve"] or not current["available"]:
                return 507
            os.link(tmp, path)
            self.used += need
            self.files += 1
            sync_parent(self.home)
            return 201
        finally:
            tmp.unlink(missing_ok=True)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def handle(self):
        self.connection.settimeout(12)
        super().handle()

    def reply(self, code, data=b""):
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def serve(self):
        try:
            found = re.fullmatch("/sealed/v1/([0-9a-f]{64}|space)", self.path)
            if not found or self.headers.get("Transfer-Encoding"):
                raise ValueError()
            name = found[1]
            size = int(self.headers.get("Content-Length", "0"))
            vault = self.server.vault
            vault.check(self.command, name, self.headers.get("X-Time", ""), size,
                        self.headers.get("X-Proof", ""))
            if self.command == "GET":
                return self.reply(200, vault.get(name))
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError()
            if self.command == "POST":
                if hashlib.sha256(data).hexdigest() != name or vault.read_only():
                    raise ValueError()
                # An additional PC signature is mandatory. This packet is never a media object.
                return self.reply(self.server.on_publication(data.decode("ascii")))
            return self.reply(vault.put(name, data))
        except FileNotFoundError:
            return self.reply(404)
        except (InvalidSignature, OSError, ValueError, OverflowError):
            return self.reply(403)

    do_POST = do_PUT = do_GET = serve


class InternalServer(HTTPServer):
    def verify_request(self, request, address):
        return ipaddress.ip_address(address[0]).is_private


def handle_publication(packet, module, guard, read_only):
    import production_history as history
    import retention
    proof = history.verify(packet, time.time(), allow_links=True)
    if proof["channel"] != "russia" or read_only():
        raise ValueError()
    with guard.lock, history.LOCK:
        if guard._read() is not None or guard._busy():
            return 503
        lock = retention._acquire_lock(module.OUTPUT_DIR)
        if lock is None:
            return 503
        try:
            result = history.cleanup(module.OUTPUT_DIR, packet, True, lambda d: not read_only())
        except history.Hold as exc:
            print(f"[production-history] held={exc}", flush=True)
            return 503 if str(exc) in {"busy", "changed", "writing"} else 200
        except Exception as exc:
            print("[production-history] error=" + type(exc).__name__, flush=True)
            return 503
        finally:
            lock.unlink(missing_ok=True)
        print(f"[production-history] diagram={result}", flush=True)
    return 200


def start(root, read_only, module=None, guard=None):
    if not os.environ.get("RENDER_SERVICE_ID") or read_only():
        return
    try:
        vault = Storage(root, read_only, PUBLIC)
        server = InternalServer(("0.0.0.0", PORT), Handler)
        server.vault = vault
        server.on_publication = lambda packet: handle_publication(packet, module, guard, read_only)
        print("[production-history] policy=studio-history-v1 ready=diagram", flush=True)
        threading.Thread(target=server.serve_forever, daemon=True, name="sealed-store").start()
        host = os.environ.get("RENDER_DISCOVERY_SERVICE", "").removesuffix("-discovery")
        print(f"[sealed-store] internal={host} port={PORT} " +
              " ".join(f"{k}={v}" for k, v in vault.space().items()), flush=True)
    except Exception as exc:
        print("[sealed-store] unavailable=" + type(exc).__name__, flush=True)
