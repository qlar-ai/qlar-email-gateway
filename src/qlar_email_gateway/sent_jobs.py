"""Which reply jobs this gateway already sent, so one that Qlar hands out again is not sent again.

Qlar hands a job out again when the answer that carried it, or the result, was lost. Only this
gateway can tell whether the email went out: the job id is written to disk before the SMTP
connection is opened, and its result once there is one. Neither the recipient nor any text is kept.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger("qlar_email_gateway.sent_jobs")

FILE_NAME = "gateway-jobs.json"
#: Longer than a job can live at Qlar (its 10-minute expiry, 15 minutes in all).
KEEP_SECONDS = 3600.0
KEEP_JOBS = 500


class SentJobs:
    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        self._path = path
        self._clock = clock
        self._lock = threading.Lock()

    def find(self, job_id: str) -> dict[str, Any] | None:
        """`{"result": ...}` of a job started before; its result is None when it never got one."""
        # Read from disk each time: it is rare, and another process may share this state folder.
        with self._lock:
            return self._load().get(job_id)

    def started(self, job_id: str) -> None:
        self._put(job_id, None)

    def finished(self, job_id: str, result: dict[str, Any]) -> None:
        self._put(job_id, result)

    def _put(self, job_id: str, result: dict[str, Any] | None) -> None:
        now = self._clock()
        with self._lock:
            jobs = self._load()
            jobs[job_id] = {"at": now, "result": result}
            kept = sorted(
                ((key, job) for key, job in jobs.items() if now - job["at"] < KEEP_SECONDS),
                key=lambda item: item[1]["at"],
            )[-KEEP_JOBS:]
            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                temporary = self._path.with_name(self._path.name + ".tmp")
                temporary.write_text(json.dumps(dict(kept)), encoding="utf-8")
                os.replace(temporary, self._path)
            except OSError as error:
                # A disk problem must not stop replies; it only costs the protection after a restart.
                logger.error("could not write %s (%s)", self._path, error)

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        return {
            key: job
            for key, job in data.items()
            if isinstance(job, dict) and isinstance(job.get("at"), int | float)
        }
