"""Runs due briefing schedules on an interval, in a background thread of the API process or from
``ibn-sina scheduler``. Several processes may run one: the store hands each due occurrence to one of them.
This stands in for the Temporal workflows in README section 3 until that infrastructure exists."""

from __future__ import annotations

import logging
import threading

from ibn_sina.briefing.service import BriefingService

log = logging.getLogger(__name__)


class BriefingScheduler:
    def __init__(self, service: BriefingService, interval_seconds: float = 30) -> None:
        self.service = service
        self.interval = interval_seconds
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def tick(self) -> int:
        try:
            return len(self.service.run_due())
        except Exception:  # noqa: BLE001 - keep the loop alive through database hiccups
            log.exception("briefing scheduler tick failed")
            return 0

    def run_forever(self) -> None:
        while not self._stop.is_set():
            ran = self.tick()
            if ran:
                log.info("generated %d scheduled briefing(s)", ran)
            self._stop.wait(self.interval)

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self.run_forever, name="briefing-scheduler", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 10) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            self._thread = None
