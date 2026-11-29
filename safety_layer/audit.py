"""Structured, append-only decision log (JSON Lines) plus an in-memory tail."""

from __future__ import annotations

import json
import logging
import os
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

log = logging.getLogger("safety.audit")


class AuditLog:
    def __init__(self, path: str | None, keep: int = 500) -> None:
        self.path = path
        self._recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self._lock = threading.Lock()
        self.counters = {"allowed": 0, "blocked": 0}
        # (source, rule, allowed) -> count, for the dashboard's rule summary.
        self.rule_counts: dict[tuple[str, str, bool], int] = {}
        self._seq = 0
        if path:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)

    def record(self, **entry: Any) -> dict[str, Any]:
        with self._lock:
            self._seq += 1
            seq = self._seq
        entry = {"id": seq, "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **entry}
        line = json.dumps(entry, default=str, separators=(",", ":"))
        with self._lock:
            self._recent.append(entry)
            if entry.get("kind") == "command":
                allowed = bool(entry.get("allowed"))
                self.counters["allowed" if allowed else "blocked"] += 1
                key = (str(entry.get("source")), str(entry.get("rule")), allowed)
                self.rule_counts[key] = self.rule_counts.get(key, 0) + 1
            if self.path:
                try:
                    with open(self.path, "a", encoding="utf-8") as fh:
                        fh.write(line + "\n")
                except OSError:
                    log.exception("could not write audit log %s", self.path)
        return entry

    def recent(self, limit: int = 50, after: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            items = [e for e in self._recent if e["id"] > after] if after else list(self._recent)
            return items[-limit:]

    def rule_summary(self) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"source": s, "rule": r, "allowed": a, "count": c}
                for (s, r, a), c in sorted(self.rule_counts.items(), key=lambda kv: -kv[1])
            ]
