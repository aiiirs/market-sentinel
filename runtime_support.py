"""Small, dependency-free helpers for supervised jobs."""
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def check_webhook(response):
    response.raise_for_status()
    body = response.json()
    codes = [body[key] for key in ("code", "StatusCode") if key in body]
    if not codes or any(type(code) is not int or code != 0 for code in codes):
        raise RuntimeError("WebhookRejected")


class Heartbeat:
    """Never export message bodies, exception text or environment values."""

    def __init__(self):
        self.path = os.getenv("MARKET_SENTINEL_HEARTBEAT")
        self.fields = {"pid": os.getpid(), "failures": 0}

    def update(self, phase, success=None, **fields):
        if not self.path:
            return
        if success:
            self.fields.update(failures=0, last_success=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        elif success is False:
            self.fields["failures"] += 1
        self.fields.update(phase=phase, timestamp=time.time(), **fields)
        try:
            write_json(Path(self.path), self.fields)
        except OSError:
            logging.warning("Heartbeat write failed")
