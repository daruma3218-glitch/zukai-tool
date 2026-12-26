import base64
import hashlib
from http.client import HTTPResponse
import os
from socket import create_connection
import threading
import time
from types import SimpleNamespace

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import sealed_materials as peer


def test_signed_internal(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    paused = []
    vault = peer.Storage(tmp_path, lambda: bool(paused), key.public_key().public_bytes_raw().hex())
    server = peer.InternalServer(("127.0.0.1", 0), peer.Handler)
    server.vault = vault
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(peer.shutil, "disk_usage", lambda _: SimpleNamespace(total=10**10, free=6*10**9))
    def request(verb, name, data=b"", delta=0, signed=True):
        t = int(time.time())+delta
        proof = key.sign(f"v1 {verb} {name} {t} {len(data)}".encode())
        # 不正な要求は本文を読む前に拒否される。小さい試験データをヘッダーとまとめて
        # 送って、応答後の追加送信によるWindowsの接続中断を避ける。
        headers = [f"{verb} /sealed/v1/{name} HTTP/1.1", f"Host: 127.0.0.1:{server.server_port}",
                   f"Content-Length: {len(data)}", "Connection: close"]
        if signed:
            headers.extend([f"X-Time: {t}", "X-Proof: " + base64.b64encode(proof).decode()])
        with create_connection(server.server_address, timeout=2) as sock:
            sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii") + data)
            with HTTPResponse(sock, method=verb) as res:
                res.begin()
                return res.status, res.read()
    try:
        payload = b"SMV1"+os.urandom(75)
        name = hashlib.sha256(payload).hexdigest()
        proof = b"A" * 192
        token = hashlib.sha256(proof).hexdigest()
        server.on_publication = lambda p: 200 if p.encode() == proof else 403
        assert request("POST", token, proof, signed=False)[0] == 403
        assert request("POST", token, b"B"*192)[0] == 403
        assert request("POST", token, proof)[0] == 200
        assert request("GET", token)[0] == 404
        assert request("GET", "space")[0] == 200
        assert request("GET", "space", signed=False)[0] == 403
        assert request("GET", name)[0] == 404
        assert request("PUT", name, payload, -500)[0] == 403
        assert request("PUT", name, payload[:-1])[0] == 403
        assert request("PUT", "../escape", payload)[0] == 403
        assert request("PUT", name, payload)[0] == 201
        assert request("PUT", name, payload)[0] == 200
        assert request("GET", name) == (200, payload)
        assert request("GET", name, signed=False)[0] == 403
        assert request("DELETE", name)[0] == 501
        assert vault.files == 1
        (vault.home/name).write_bytes(b"tamper"*8)
        assert request("GET", name)[0] == 403
        assert request("PUT", name, payload)[0] == 403
        paused.append(True)
        assert not vault.space()["available"]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


def test_reserve_and_ceiling(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    v = peer.Storage(tmp_path, lambda: False, key.public_key().public_bytes_raw().hex())
    fs = SimpleNamespace(total=10**10, free=2_600_000_000)
    monkeypatch.setattr(peer.shutil, "disk_usage", lambda _: fs)
    data = b"SMV1"+os.urandom(90)
    name = hashlib.sha256(data).hexdigest()
    assert v.put(name, data) == 507
    # 公開後の片付けで空いた分は、図解の生成のために残す（控えは、もっと余裕ができるまで送り側で待つ）
    fs.free = 4_600_000_000
    assert v.space()["available"] == 0 and v.put(name, data) == 507 and not list(v.home.iterdir())
    fs.free = 7_000_000_000
    assert v.space()["available"] == peer.CAP
    v.used = peer.CAP - 1
    assert v.put(name, data) == 507 and not list(v.home.iterdir())
    with pytest.raises(ValueError):
        v.put("..", data)
    with pytest.raises(ValueError):
        peer.Storage(tmp_path, lambda: True, key.public_key().public_bytes_raw().hex())
