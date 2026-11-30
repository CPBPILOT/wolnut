"""Shared runtime status between the monitor thread and the web UI."""
import collections
import logging
import threading
import time

_lock = threading.Lock()

_status = {
    "configured": False,
    "config_error": None,
    "ups_name": None,
    "ups_reachable": False,
    "ups_status": None,
    "battery_percent": None,
    "phase": "starting",   # starting | unconfigured | normal | on_battery | restoring
    "phase_detail": "",
    "last_poll": None,
    "clients": {},
}

# Signalled by the web UI when the config file changes.
reload_event = threading.Event()


def update(**kwargs):
    with _lock:
        _status.update(kwargs)


def set_clients(clients: dict):
    with _lock:
        _status["clients"] = clients


def snapshot() -> dict:
    with _lock:
        data = dict(_status)
        data["clients"] = {k: dict(v) for k, v in _status["clients"].items()}
    data["now"] = time.time()
    return data


class RingBufferHandler(logging.Handler):
    """Keeps the most recent log lines in memory for the web UI."""

    def __init__(self, capacity: int = 500):
        super().__init__()
        self.records = collections.deque(maxlen=capacity)
        self._seq = 0

    def emit(self, record):
        try:
            msg = self.format(record)
        except Exception:
            msg = record.getMessage()
        with _lock:
            self._seq += 1
            self.records.append({
                "id": self._seq,
                "time": record.created,
                "level": record.levelname,
                "message": msg,
            })

    def since(self, after_id: int = 0) -> list:
        with _lock:
            return [r for r in self.records if r["id"] > after_id]


log_buffer = RingBufferHandler()
log_buffer.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger("wolnut").addHandler(log_buffer)
