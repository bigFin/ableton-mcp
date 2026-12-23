"""The shared stdlib-only transport. No Live objects cross this boundary."""

import json
import struct
from time import monotonic

MAX_FRAME = 4 * 1024 * 1024


class UnknownMethod(Exception):
    pass


def read_frame(sock, timeout):
    deadline = monotonic() + timeout

    def read_exact(length):
        data = bytearray()
        while len(data) < length:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Frame receive deadline exceeded")
            sock.settimeout(remaining)
            chunk = sock.recv(min(length - len(data), 65536))
            if not chunk:
                raise EOFError("Connection closed before the complete frame arrived")
            data.extend(chunk)
        return data

    length, = struct.unpack("!I", read_exact(4))
    if not 0 < length <= MAX_FRAME:
        raise ValueError("Frame must contain between 1 byte and 4 MiB")
    return json.loads(read_exact(length).decode("utf-8"))


def write_frame(sock, message, timeout):
    data = json.dumps(message, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_FRAME:
        raise ValueError("JSON payload exceeds the 4 MiB frame limit; narrow the request")
    sock.settimeout(timeout)
    sock.sendall(struct.pack("!I", len(data)) + data)


def rpc_error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def rpc_result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}
