import binascii
import json
import socket
import ssl
import sys


DEFAULT_ORIGIN = "https://windlantern.wabitronics.com"
MAX_RESPONSE_BYTES = 65536


def _ca_data(data, micropython):
    if data.startswith(b"-----BEGIN CERTIFICATE-----"):
        if micropython:
            lines = data.splitlines()
            return binascii.a2b_base64(b"".join(line for line in lines if not line.startswith(b"-----")))
        return data.decode("ascii")
    return data


def endpoint_parts(endpoint, trusted_origin=DEFAULT_ORIGIN):
    if not isinstance(endpoint, str) or not endpoint.startswith(trusted_origin + "/"):
        raise ValueError("Settings endpoint is not on the trusted HTTPS origin")
    if not trusted_origin.startswith("https://"):
        raise ValueError("Trusted origin must use HTTPS")
    authority = trusted_origin[8:]
    if not authority or any(c in authority for c in "/?#@\r\n"):
        raise ValueError("Invalid trusted origin")
    if endpoint.find("?") != -1 or endpoint.find("#") != -1 or any(c in endpoint for c in "\r\n "):
        raise ValueError("Invalid settings endpoint")
    if ":" in authority:
        host, port_text = authority.rsplit(":", 1)
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise ValueError("Invalid trusted origin port")
        port = int(port_text)
    else:
        host, port = authority, 443
    if not host or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-." for c in host):
        raise ValueError("Invalid trusted origin hostname")
    return host, port, authority, endpoint[len(trusted_origin):]


def _read_exact(stream, size):
    chunks = []
    while size:
        data = stream.read(size)
        if not data:
            raise OSError("Incomplete HTTP response")
        chunks.append(data)
        size -= len(data)
    return b"".join(chunks)


def _response_body(stream, headers):
    if headers.get("transfer-encoding", "").lower() == "chunked":
        chunks = []
        total = 0
        while True:
            size = int(stream.readline().split(b";", 1)[0].strip(), 16)
            if size == 0:
                while stream.readline().strip():
                    pass
                return b"".join(chunks)
            total += size
            if total > MAX_RESPONSE_BYTES:
                raise ValueError("HTTP response too large")
            chunks.append(_read_exact(stream, size))
            if _read_exact(stream, 2) != b"\r\n":
                raise ValueError("Invalid chunked response")
    if "content-length" in headers:
        size = int(headers["content-length"])
        if size < 0 or size > MAX_RESPONSE_BYTES:
            raise ValueError("Invalid HTTP response length")
        return _read_exact(stream, size)
    chunks = []
    total = 0
    while True:
        chunk = stream.read(1024)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            raise ValueError("HTTP response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def request(method, endpoint, path, payload=None, key=None, trusted_origin=DEFAULT_ORIGIN,
            ca_file="lantern_ca.pem"):
    host, port, authority, _ = endpoint_parts(endpoint, trusted_origin)
    if method not in ("GET", "POST") or not path.startswith("/") or any(c in path for c in "\r\n "):
        raise ValueError("Invalid request")
    if key is not None and (len(key) != 64 or any(c not in "0123456789abcdef" for c in key)):
        raise ValueError("Invalid lantern key")
    with open(ca_file, "rb") as source:
        ca = source.read()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cadata=_ca_data(ca, sys.implementation.name != "cpython"))
    address = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)[0]
    stream = socket.socket(address[0], socket.SOCK_STREAM, address[2])
    reader = None
    try:
        stream.settimeout(5)
        stream.connect(address[-1])
        stream = context.wrap_socket(stream, server_hostname=host)
        body = json.dumps(payload).encode() if payload is not None else b""
        headers = ("%s %s HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n"
                   "Accept: application/json\r\n" % (method, path, authority))
        if key is not None:
            headers += "Authorization: Bearer %s\r\n" % key
        if payload is not None:
            headers += "Content-Type: application/json\r\nContent-Length: %d\r\n" % len(body)
        data = headers.encode() + b"\r\n" + body
        while data:
            written = stream.write(data)
            if not written:
                raise OSError("HTTP request write failed")
            data = data[written:]
        reader = stream.makefile("rb") if sys.implementation.name == "cpython" else stream
        status_line = reader.readline().split(None, 2)
        if len(status_line) < 2:
            raise ValueError("Invalid HTTP status")
        status = int(status_line[1])
        response_headers = {}
        while True:
            line = reader.readline()
            if not line:
                raise OSError("Incomplete HTTP headers")
            if line == b"\r\n":
                break
            name, value = line.decode().split(":", 1)
            response_headers[name.lower()] = value.strip()
        return status, json.loads(_response_body(reader, response_headers))
    finally:
        if reader is not None and reader is not stream:
            reader.close()
        stream.close()
