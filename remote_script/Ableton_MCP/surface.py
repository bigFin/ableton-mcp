"""Keep Live object access on Live's control-surface thread."""

import importlib
import json
import os

import Live
from _Framework.ControlSurface import ControlSurface

from . import operations as ops_module
from .transport import Bridge


class AbletonMCP(ControlSurface):
    def __init__(self, c_instance):
        self.bridge = None
        self._drain_timer = None
        super().__init__(c_instance)
        self.operations = ops_module.Operations(Live, self.song)
        self.log_message("Ableton_MCP startup: " + json.dumps(self.operations.telemetry()))
        try:
            port = int(os.environ.get("ABLETON_MCP_PORT", "3360"))
            if not 1 <= port <= 65535:
                raise ValueError("ABLETON_MCP_PORT must be between 1 and 65535")
            self.bridge = Bridge(port, self._dispatch)
        except (OSError, ValueError) as exc:
            self.log_message(f"Ableton_MCP could not start its loopback server: {exc}")
        else:
            self._start_drain_timer()
            self.log_message(f"Ableton_MCP listening at 127.0.0.1:{self.bridge.port}")

    def _dispatch(self, method, params):
        if method == "reload":
            if params:
                raise ValueError("reload does not take arguments")
            reloaded = importlib.reload(ops_module)
            new_ops = reloaded.Operations(Live, self.song)
            new_ops.refresh_song()
            self.operations = new_ops
            self.log_message("Ableton_MCP reloaded operations module")
            return {"ok": True, "reloaded": "operations", "set_generation": self.operations.generation}
        return self.operations.dispatch(method, params)

    def _start_drain_timer(self):
        timer_cls = getattr(getattr(Live, "Base", None), "Timer", None)
        if timer_cls is None:
            return
        try:
            self._drain_timer = timer_cls(callback=self._drain, interval=20, repeat=True)
            self._drain_timer.start()
        except Exception as exc:
            self._drain_timer = None
            self.log_message(f"Ableton_MCP falling back to update_display ticks: {exc}")

    def _drain(self):
        if self.bridge is not None:
            self.bridge.drain()

    def update_display(self):
        super().update_display()
        self._drain()

    def disconnect(self):
        try:
            if self._drain_timer is not None:
                try:
                    self._drain_timer.stop()
                except Exception:
                    pass
                self._drain_timer = None
            if self.bridge is not None:
                self.bridge.close()
                self.bridge = None
        finally:
            super().disconnect()
