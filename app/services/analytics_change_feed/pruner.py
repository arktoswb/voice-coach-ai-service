"""Prunes the change feed on a timer, so changes are deleted by the retention
rules even while analytics does not call."""

import logging
import threading

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import AppConfig
from app.services.analytics_change_feed.service import prune

logger = logging.getLogger(__name__)


class AnalyticsChangeFeedPruner:
    def __init__(self, config: AppConfig, session_factory: sessionmaker[Session]):
        self.config = config
        self.session_factory = session_factory
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        """Prune now, then every prune_interval_seconds, in a thread."""
        self._thread = threading.Thread(
            target=self._run, name="change-feed-pruner", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()

    def _run(self) -> None:
        interval = self.config.analytics_change_feed.retention.prune_interval_seconds
        while not self._stop.is_set():
            try:
                with self.session_factory() as db:
                    prune(db, self.config)
            except Exception:
                # ERROR: pruning is plain SQL on our own tables, so a failure
                # is a bug, and changes past the retention policy stay until
                # it is fixed. Lowering the level would hide it from the
                # error tracker.
                logger.exception("Pruning the change feed failed")
            self._stop.wait(interval)
