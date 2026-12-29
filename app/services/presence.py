"""Who is there, how the site is doing, and when an organiser should be told.

Hundreds of requests a second only leave a note in memory here (`seen`, `count`). A thread
writes the notes of its process to the database every 15 seconds, all at once.

Looking for trouble is the work of the background service (or of the one process that does
everything). It leaves a sign of life each minute. The copies that only show pages look for that
sign: without it exams are not marked or closed, so they raise the alarm themselves. An alert is
written with a unique key, so of several processes one raises it.

Alerts go to phones through a Telegram bot, if NBO_ALERT_TELEGRAM_TOKEN and
NBO_ALERT_TELEGRAM_CHATS are set. A message holds counts and names of schools, never of students.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from app.config import settings
from app.db import utcnow
from app.models.control import AttemptPresence, ExamAlert, SiteMinute
from app.models.exam import Exam

log = logging.getLogger("nbo")

FLUSH_SECONDS = 15.0
KEEP = timedelta(days=30)
WORKER_SILENT = timedelta(minutes=4)  # a restart must not raise an alarm
PERIOD = 900  # a problem that goes on is told again after this many seconds
WORKER = secrets.token_hex(6)

# When to tell an organiser. Guesses until the rehearsals (issue 78).
LEAST_SAVES = 50
SLOW_SHARE = 0.10
BAD_SHARE = 0.02
SILENT_SHARE, LEAST_SILENT = 0.20, 10
SCHOOL_SHARE, LEAST_IN_SCHOOL = 0.60, 5

_lock = threading.Lock()
_stop = threading.Event()
_seen: dict[int, tuple[int, datetime]] = {}
_counts: dict[tuple[datetime, str], list] = {}


# --------------------------------------------------------------------------- #
# Notes in memory
# --------------------------------------------------------------------------- #
def seen(attempt_id: int, exam_id: int) -> None:
    with _lock:
        _seen[attempt_id] = (exam_id, utcnow())


def count(path: str, status: int, seconds: float) -> None:
    """One request that was answered. `status` 0 stands for a crash."""
    kind = "save" if path.endswith("/sync") else "page"
    minute = utcnow().replace(second=0, microsecond=0)
    with _lock:
        row = _counts.setdefault((minute, kind), [0, 0, 0, 0, 0.0])
        row[0] += 1
        if status == 503:
            row[2] += 1
        elif status == 0 or status >= 500:
            row[1] += 1
        row[3] += seconds > 1
        row[4] += seconds


def flush(db: Session) -> None:
    """Write the notes of this process. Commits. If it fails they are lost, which is no harm."""
    global _seen, _counts
    with _lock:
        there, counted = _seen, _counts
        _seen, _counts = {}, {}
    dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
    # In one order, so that two processes never wait for each other.
    rows = [{"attempt_id": a, "exam_id": e, "seen_at": at} for a, (e, at) in sorted(there.items())]
    if rows:
        insert = dialect.insert(AttemptPresence)
        for at in range(0, len(rows), 500):
            db.execute(insert.on_conflict_do_update(
                index_elements=["attempt_id"], set_={"seen_at": insert.excluded.seen_at}
            ), rows[at:at + 500])
    if counted:
        insert = dialect.insert(SiteMinute)
        names = ("requests", "errors", "refused", "slow", "seconds")
        db.execute(insert.on_conflict_do_update(
            index_elements=["minute", "worker", "kind"],
            set_={n: getattr(SiteMinute, n) + getattr(insert.excluded, n) for n in names},
        ), [{"minute": minute, "worker": WORKER, "kind": kind, **dict(zip(names, row))}
            for (minute, kind), row in counted.items()])
    db.commit()


def beat(db: Session) -> None:
    """The background work is being done. Commits."""
    insert = (postgresql if db.get_bind().dialect.name == "postgresql" else sqlite).insert(SiteMinute)
    db.execute(insert.values(
        minute=utcnow().replace(second=0, microsecond=0), worker=WORKER, kind="worker",
        requests=0, errors=0, refused=0, slow=0, seconds=0.0,
    ).on_conflict_do_nothing())
    db.commit()


def worker_missing(db: Session) -> bool:
    """Nobody does the background work."""
    return db.scalar(select(SiteMinute.id).where(
        SiteMinute.kind == "worker", SiteMinute.minute > utcnow() - WORKER_SILENT).limit(1)) is None


def clean(db: Session) -> None:
    old = utcnow() - KEEP
    db.execute(delete(SiteMinute).where(SiteMinute.minute < old))
    db.execute(delete(AttemptPresence).where(AttemptPresence.seen_at < old))
    db.commit()


# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #
def trouble(site: dict, schools: list[dict]) -> list[tuple[str, dict]]:
    """What is wrong, as (kind, details). A pure function."""
    found: list[tuple[str, dict]] = []
    saves, bad = site["saves"], site["errors"] + site["refused"]
    if saves >= LEAST_SAVES:
        if bad >= 5 and bad / saves >= BAD_SHARE:
            found.append(("errors", {"count": bad, "of": saves}))
        if site["slow"] / saves >= SLOW_SHARE:
            found.append(("slow", {"count": site["slow"], "of": saves}))
    writing, silent = (sum(s[k] for s in schools) for k in ("writing", "silent"))
    if silent >= LEAST_SILENT and silent / writing >= SILENT_SHARE:
        found.append(("silent", {"count": silent, "of": writing}))
    for s in schools:
        if s["id"] is not None and s["writing"] >= LEAST_IN_SCHOOL and s["silent"] / s["writing"] >= SCHOOL_SHARE:
            found.append((f"school:{s['id']}", {"count": s["silent"], "of": s["writing"], "school": s["name"]}))
    return found


def look(db: Session, more: list[tuple[str, dict]] = ()) -> list[ExamAlert]:
    """Raise what is new for the exams that people are writing now, and `more`. Commits."""
    from app.services import control  # it is not needed for the notes above

    now = utcnow()
    exam_ids = list(db.scalars(
        select(AttemptPresence.exam_id).where(AttemptPresence.seen_at > now - timedelta(minutes=10)).distinct()
    ))
    if not exam_ids:
        return []
    dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
    site = control.site(db, now, minutes=2)
    raised = []
    for exam_id in exam_ids:
        exam = db.get(Exam, exam_id)
        if exam is None or exam.mode == "practice":
            continue
        for kind, details in [*trouble(site, control.schools(db, exam_id, now)), *more]:
            new = db.scalar(
                dialect.insert(ExamAlert)
                .values(exam_id=exam_id, kind=kind, period=int(now.timestamp()) // PERIOD, details=details)
                .on_conflict_do_nothing().returning(ExamAlert.id)
            )
            if new is not None:
                raised.append(new)
    db.commit()
    alerts = [db.get(ExamAlert, i) for i in raised]
    for alert in alerts:
        log.warning("exam %s: %s %s", alert.exam_id, alert.kind, alert.details)
        if phones():
            alert.error = send(alert_text(db.get(Exam, alert.exam_id).title, alert))
            alert.sent_at = None if alert.error else utcnow()
            db.commit()
    return alerts


def alert_text(title: str, alert: ExamAlert) -> str:
    from app.services.i18n import translate

    kind = alert.kind.split(":")[0]
    return f"⚠️ {title}\n" + translate(f"live.alert.{kind}", settings.default_locale, **alert.details)


def phones() -> list[str]:
    """The chats that get alerts; empty if that is not set up."""
    if not settings.alert_telegram_token:
        return []
    return [c.strip() for c in settings.alert_telegram_chats.split(",") if c.strip()]


def send(text: str) -> str | None:
    """Send to every phone. Returns what went wrong, without the token, which is in the address."""
    problem = None
    for chat in phones():
        request = urllib.request.Request(
            f"https://api.telegram.org/bot{settings.alert_telegram_token}/sendMessage",
            data=json.dumps({"chat_id": chat, "text": text}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            urllib.request.urlopen(request, timeout=10).close()
        except urllib.error.HTTPError as error:
            problem = f"Telegram answered {error.code}"
        except Exception as error:  # noqa: BLE001 - whatever it is, the exam goes on
            problem = f"Telegram cannot be reached ({type(error).__name__})"
    return problem


# --------------------------------------------------------------------------- #
# The thread
# --------------------------------------------------------------------------- #
def tick(db: Session, works: bool, up: float = 1e9) -> None:
    """What follows the notes. `works`: this process does the background work. `up`: for how many
    seconds it has been running; everything that starts together gets time to start."""
    if works:
        beat(db)
        look(db)
    elif up > WORKER_SILENT.total_seconds() and worker_missing(db):
        log.warning("no background service: exams are not marked or closed (NBO_ROLE, docs/SCALING.md)")
        look(db, [("worker", {})])


def start(session_factory) -> threading.Thread:
    _stop.clear()

    works = settings.role != "web"

    def loop() -> None:
        cleaned, began = 0.0, time.monotonic()
        while not _stop.wait(FLUSH_SECONDS):
            try:
                with session_factory() as db:
                    flush(db)
                    tick(db, works, time.monotonic() - began)
                    if works and (time.monotonic() - cleaned > 86400 or not cleaned):
                        clean(db)
                        cleaned = time.monotonic()
            except Exception:
                log.exception("watching over the exam failed")

    thread = threading.Thread(target=loop, name="presence", daemon=True)
    thread.start()
    return thread


def stop() -> None:
    _stop.set()
