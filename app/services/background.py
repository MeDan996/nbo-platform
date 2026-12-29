"""Starts and stops the work of this process that no page waits for.

What runs depends on NBO_ROLE. Every process that shows pages writes its own notes about them
(presence). Marking, closing exams, measures and imports run in the process that has the role
`all` or `worker`. They take their work from the database under a lease or a lock, so it does no
harm if several processes do them.

Never decide by the role whether a page has to do such work itself: that is what
`settings.closing_workers` and its like say, and they are the same in every process.
"""
from __future__ import annotations

import logging
import threading
import time

from app.config import settings
from app.services import closing, exam_metrics, marking, presence
from app.services.imports import worker

log = logging.getLogger("nbo")

# How long to wait for the threads when the process is told to stop.
PATIENCE_SECONDS = 8.0

_threads: list[threading.Thread] = []
_started: list = []


def start(session_factory) -> None:
    _threads.clear()
    _started.clear()
    if settings.role != "web":
        if settings.import_workers:
            worker.start(session_factory)  # not waited for: a model can take minutes to answer
            _started.append(worker)
        for module, wanted in ((marking, settings.marking_workers), (closing, settings.closing_workers),
                               (exam_metrics, settings.metrics_workers)):
            if wanted:
                _threads.append(module.start(session_factory))
                _started.append(module)
    if settings.presence_workers:
        _threads.append(presence.start(session_factory))
        _started.append(presence)


def stop(session_factory, patience: float | None = None) -> None:
    """Finish what is nearly done and give back the rest, so that another process takes it at once.

    Nothing depends on this: a process that is killed loses only the notes of 15 seconds, and
    its leases run out by themselves.
    """
    for module in _started:
        module.stop()
    try:
        if worker in _started:
            worker.give_back(session_factory)
    except Exception:
        log.exception("could not give back the work of imports")
    until = time.monotonic() + (PATIENCE_SECONDS if patience is None else patience)
    for thread in _threads:
        thread.join(max(0.0, until - time.monotonic()))
    if presence in _started:
        try:
            with session_factory() as db:
                presence.flush(db)
        except Exception:
            log.exception("could not write the last notes")
    _started.clear()
    _threads.clear()
