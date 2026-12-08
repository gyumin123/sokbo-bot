"""표준 라이브러리만 쓰는 아주 작은 웹소켓 클라이언트 (카카오톡 봇 게이트웨이 연결용).

텍스트 프레임 주고받기, ping 응답, close 처리만 한다. 설정 스크립트(kakao_bot_setup.py)에서만 쓴다.
"""

import base64
import hashlib
import os
import socket
import ssl
import struct
import threading
from urllib.parse import urlparse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class Closed(Exception):
    def __init__(self, code: int | None, reason: str = ""):
        super().__init__(f"웹소켓 종료 (code={code}) {reason}".strip())
        self.code = code
        self.reason = reason


def encode_frame(opcode: int, payload: bytes, mask_key: bytes | None = None) -> bytes:
    """클라이언트 → 서버 프레임 (FIN=1, 마스크 필수)."""
    mask_key = mask_key or os.urandom(4)
    head = bytes([0x80 | opcode])
    n = len(payload)
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack(">H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack(">Q", n)
    masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
    return head + mask_key + masked


def decode_frame(read) -> tuple[bool, int, bytes]:
    """read(n) 함수로 프레임 하나를 읽는다 → (fin, opcode, payload)."""
    b1, b2 = read(2)
    fin, opcode = bool(b1 & 0x80), b1 & 0x0F
    n = b2 & 0x7F
    if n == 126:
        n = struct.unpack(">H", read(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", read(8))[0]
    mask = read(4) if b2 & 0x80 else None
    data = read(n) if n else b""
    if mask:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return fin, opcode, data


class WebSocket:
    def __init__(self, url: str, timeout: float = 15):
        u = urlparse(url)
        port = u.port or (443 if u.scheme == "wss" else 80)
        sock = socket.create_connection((u.hostname, port), timeout=timeout)
        if u.scheme == "wss":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=u.hostname)
        self.sock = sock
        self._lock = threading.Lock()
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        req = (f"GET {path} HTTP/1.1\r\nHost: {u.hostname}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        sock.sendall(req.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("웹소켓 핸드셰이크 중 연결이 끊겼습니다")
            resp += chunk
        head, self._buf = resp.split(b"\r\n\r\n", 1)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise ConnectionError(f"웹소켓 연결 실패: {lines[0]}")
        expect = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        headers = {k.strip().lower(): v.strip() for k, v in (l.split(":", 1) for l in lines[1:] if ":" in l)}
        if headers.get("sec-websocket-accept") != expect:
            raise ConnectionError("웹소켓 핸드셰이크 검증 실패")
        sock.settimeout(None)

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise Closed(None, "연결 끊김")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send_text(self, text: str) -> None:
        with self._lock:
            self.sock.sendall(encode_frame(0x1, text.encode()))

    def recv_text(self) -> str:
        parts = []
        while True:
            fin, op, data = decode_frame(self._read)
            if op == 0x9:  # ping
                with self._lock:
                    self.sock.sendall(encode_frame(0xA, data))
                continue
            if op == 0xA:
                continue
            if op == 0x8:
                code = struct.unpack(">H", data[:2])[0] if len(data) >= 2 else None
                raise Closed(code, data[2:].decode("utf-8", "replace"))
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8")

    def close(self) -> None:
        try:
            with self._lock:
                self.sock.sendall(encode_frame(0x8, struct.pack(">H", 1000)))
        except OSError:
            pass
        self.sock.close()
