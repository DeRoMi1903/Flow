"""Minimal RFC6455 WebSocket server + client for TactOS (no dependencies).

Supports text messages, ping/pong, close, and optionally
permessage-deflate (raw deflate, context takeover) which both
pywebview's JS client and modern browsers negotiate.
"""
import base64
import hashlib
import os
import socket
import struct
import threading
import zlib

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def accept_key(key):
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


class WSError(Exception):
    pass


class WSConnection:
    """Blocking websocket connection over an accepted TCP socket."""

    def __init__(self, sock, rfile, wfile, deflate=False):
        self.sock = sock
        self.rfile = rfile
        self.wfile = wfile
        self.deflate = deflate
        self._inflater = zlib.decompressobj(-zlib.MAX_WBITS) if deflate else None
        self._deflater = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -zlib.MAX_WBITS) if deflate else None
        self._send_lock = threading.Lock()
        self.closed = False

    # -------- low level
    def _read_exact(self, n):
        data = self.rfile.read(n)
        if data is None or len(data) < n:
            raise WSError("connection closed")
        return data

    def recv(self):
        """Return (opcode, payload bytes). opcode 1=text, 2=binary, 8=close, 9=ping, 10=pong."""
        while True:
            try:
                b1, b2 = self._read_exact(2)
            except WSError:
                self.closed = True
                return 8, b""
            fin = b1 & 0x80
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            length = b2 & 0x7F
            rsv1 = b1 & 0x40
            if length == 126:
                length = struct.unpack(">H", self._read_exact(2))[0]
            elif length == 127:
                length = struct.unpack(">Q", self._read_exact(8))[0]
            mask = self._read_exact(4) if masked else b"\x00\x00\x00\x00"
            payload = self._read_exact(length) if length else b""
            if masked:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            compressed = bool(rsv1)
            if compressed and self._inflater is not None:
                try:
                    payload = self._inflater.decompress(payload)
                except zlib.error:
                    pass
            if not fin and opcode in (1, 2):
                # continuation frames: gather
                chunks = [payload]
                while True:
                    b1, b2 = self._read_exact(2)
                    op = b1 & 0x0F
                    ln = b2 & 0x7F
                    if ln == 126:
                        ln = struct.unpack(">H", self._read_exact(2))[0]
                    elif ln == 127:
                        ln = struct.unpack(">Q", self._read_exact(8))[0]
                    m = self._read_exact(4) if (b2 & 0x80) else b"\x00\x00\x00\x00"
                    pl = self._read_exact(ln) if ln else b""
                    if b2 & 0x80:
                        pl = bytes(c ^ m[i % 4] for i, c in enumerate(pl))
                    if (b1 & 0x40) and self._inflater is not None:
                        try:
                            pl = self._inflater.decompress(pl)
                        except zlib.error:
                            pass
                    chunks.append(pl)
                    if b1 & 0x80:
                        break
                payload = b"".join(chunks)
            if opcode == 9:  # ping
                self._send_frame(10, payload)
                continue
            if opcode == 10:
                continue
            return opcode, payload

    def _send_frame(self, opcode, payload, compress=False):
        header = bytearray()
        header.append(0x80 | (0x40 if compress else 0) | opcode)
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header += struct.pack(">H", n)
        else:
            header.append(127)
            header += struct.pack(">Q", n)
        self.wfile.write(header + payload)
        self.wfile.flush()

    def send(self, data):
        if isinstance(data, str):
            opcode, payload = 1, data.encode()
        else:
            opcode, payload = 2, data
        compressed = False
        if self.deflater_ok():
            try:
                comp = self._deflater.compress(payload) + self._deflater.flush(zlib.Z_SYNC_FLUSH)
                if len(comp) < len(payload):
                    payload, compressed = comp, True
            except zlib.error:
                pass
        with self._send_lock:
            try:
                self._send_frame(opcode, payload, compressed)
            except OSError:
                self.closed = True

    def deflater_ok(self):
        return self._deflater is not None

    def close(self):
        try:
            with self._send_lock:
                self._send_frame(8, struct.pack(">H", 1000))
        except OSError:
            pass
        self.closed = True
        try:
            self.sock.close()
        except OSError:
            pass


def handshake(rfile, wfile):
    """Perform websocket handshake on already-accepted socket files.

    Returns WSConnection or None if the request is not a websocket upgrade.
    """
    request_line = rfile.readline(65536)
    if not request_line:
        return None
    try:
        method, _path, _ver = request_line.decode("latin1").split()
    except ValueError:
        return None
    headers = {}
    while True:
        line = rfile.readline(65536)
        if not line or line in (b"\r\n", b"\n"):
            break
        try:
            k, v = line.decode("latin1").split(":", 1)
        except ValueError:
            continue
        headers[k.strip().lower()] = v.strip()

    upgrade = headers.get("upgrade", "").lower()
    if upgrade != "websocket":
        return None

    key = headers.get("sec-websocket-key", "")
    if not key:
        return None
    extensions = headers.get("sec-websocket-extensions", "")
    deflate = "permessage-deflate" in extensions
    proto = ""
    protos = headers.get("sec-websocket-protocol", "")
    if protos:
        proto = protos.split(",")[0].strip()

    response = ["HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                "Sec-WebSocket-Accept: " + accept_key(key)]
    if deflate:
        response.append("Sec-WebSocket-Extensions: permessage-deflate")
    if proto:
        response.append("Sec-WebSocket-Protocol: " + proto)
    wfile.write(("\r\n".join(response) + "\r\n\r\n").encode("latin1"))
    wfile.flush()
    return WSConnection(None, rfile, wfile, deflate=deflate)
