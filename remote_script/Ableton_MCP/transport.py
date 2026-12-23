"""One loopback I/O worker; dispatch is driven by the caller's main-thread tick."""

import queue
import socket
import threading
from time import monotonic

from .wire import UnknownMethod, read_frame, rpc_error, rpc_result, write_frame

IO_TIMEOUT = 2.0
TICK_TIMEOUT = 6.0


class Bridge:
    def __init__(self, port, dispatch):
        self.dispatch = dispatch
        self.pending = queue.Queue(maxsize=1)
        self.stopping = threading.Event()
        self.lock = threading.Lock()
        self.active = None
        self.waiter = None
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            else:
                self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.listener.bind(("127.0.0.1", port))
            self.listener.listen(8)
            self.listener.settimeout(0.25)
            self.port = self.listener.getsockname()[1]
            self.thread = threading.Thread(target=self._listen, name="Ableton_MCP TCP", daemon=True)
            self.thread.start()
        except BaseException:
            self.listener.close()
            raise

    def _listen(self):
        while not self.stopping.is_set():
            try:
                conn, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            with conn:
                with self.lock:
                    if self.stopping.is_set():
                        return
                    self.active = conn
                try:
                    self._serve(conn)
                except (OSError, EOFError):
                    pass  # A broken client must not take down the listener.
                finally:
                    with self.lock:
                        self.active = None

    def _serve(self, conn):
        try:
            request = read_frame(conn, IO_TIMEOUT)
        except (ValueError, RecursionError):
            write_frame(conn, rpc_error(None, -32700, "Invalid JSON frame"), IO_TIMEOUT)
            return
        if (not isinstance(request, dict) or request.get("jsonrpc") != "2.0"
                or not isinstance(request.get("method"), str)
                or ("id" in request and type(request["id"]) not in (str, int, type(None)))):
            write_frame(conn, rpc_error(None, -32600, "Invalid JSON-RPC request"), IO_TIMEOUT)
            return
        if "id" not in request:
            return  # The bridge only accepts calls; notifications cannot mutate Live.
        request_id = request["id"]
        event = threading.Event()
        box = {"deadline": monotonic() + TICK_TIMEOUT}
        with self.lock:
            if self.stopping.is_set():
                return
            try:
                self.pending.put_nowait((request, event, box))
            except queue.Full:
                box["response"] = rpc_error(request_id, -32000, "Live request queue is full")
            else:
                self.waiter = event
        if "response" not in box:
            event.wait(TICK_TIMEOUT)
        with self.lock:
            self.waiter = None
            if self.stopping.is_set():
                return
            box["cancelled"] = True
            response = box.get("response")
            if response is None:
                message = ("Live started the request but did not finish in time; outcome unknown, do not retry blindly"
                           if box.get("started") else "Live did not service the request in time; it was not run")
                response = rpc_error(request_id, -32000, message)
        try:
            write_frame(conn, response, IO_TIMEOUT)
        except (ValueError, RecursionError) as exc:
            write_frame(conn, rpc_error(request_id, -32000, str(exc)), IO_TIMEOUT)

    def drain(self):
        """Called exclusively from update_display(); a batch never spans ticks."""
        while not self.stopping.is_set():
            try:
                request, event, box = self.pending.get_nowait()
            except queue.Empty:
                return
            with self.lock:
                if box.get("cancelled") or monotonic() >= box["deadline"]:
                    event.set()
                    continue
                box["started"] = True
            request_id = request["id"]
            try:
                response = rpc_result(request_id, self.dispatch(request["method"], request.get("params", {})))
            except UnknownMethod as exc:
                response = rpc_error(request_id, -32601, str(exc))
            except (TypeError, ValueError, OverflowError) as exc:
                response = rpc_error(request_id, -32602, str(exc))
            except Exception as exc:
                response = rpc_error(request_id, -32000, str(exc) or type(exc).__name__)
            with self.lock:
                box["response"] = response
                event.set()

    def close(self):
        self.stopping.set()
        with self.lock:
            if self.waiter is not None:
                self.waiter.set()
            if self.active is not None:
                try:
                    self.active.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
        self.listener.close()
        self.thread.join(timeout=1.0)
        try:
            self.pending.get_nowait()
        except queue.Empty:
            pass
