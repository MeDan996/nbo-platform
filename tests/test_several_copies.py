"""Several copies of the site at the same time (issue #67)."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from app import release
from app.config import Settings, settings
from app.db import utcnow
from app.models.analytics import ExamClosing
from app.models.control import AttemptPresence, ExamAlert, SiteMinute
from app.models.enums import ImportStatus, TaskKind, TaskStatus
from app.models.exam import ExamQuestion
from app.models.imports import ImportJob, ImportTask
from app.services import background, closing, exam_engine, exam_metrics, marking, paper, presence
from app.services.i18n import translate
from app.services.imports import worker
from loadtest.balancer import Balancer
from loadtest.report import Log, as_text, summarise
from tests.conftest import make_exam, make_question, make_user, sign_in


# --- Settings ---------------------------------------------------------------- #
def test_one_service_works_as_before(monkeypatch):
    for name in ("ROLE", "COPIES", "MIGRATE_ON_START", "DATABASE_POOLER", "REQUEST_SLOTS", "IMPORT_WORKERS"):
        monkeypatch.delenv(f"NBO_{name}", raising=False)
    s = Settings(_env_file=None)
    assert (s.role, s.copies, s.migrate_on_start, s.database_pooler) == ("all", 1, True, False)
    assert s.connections == 38


@pytest.mark.parametrize("role, connections", [("all", 18), ("web", 12), ("worker", 10)])
def test_connections_of_a_process(role, connections):
    assert Settings(_env_file=None, role=role, request_slots=10, import_workers=3).connections == connections


def test_a_wrong_role_does_not_start():
    with pytest.raises(ValueError):
        Settings(_env_file=None, role="wbe")


class _Database:
    """Stands for the engine: allows `free` connections."""

    def __init__(self, free):
        self.free = free

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def scalar(self, _):
        return self.free


@pytest.mark.parametrize("values, warned", [
    ({}, False),
    ({"copies": 3}, True),
    ({"role": "web", "copies": 4}, True),
    ({"role": "web", "copies": 8, "request_slots": 8}, False),
    ({"role": "web", "copies": 9, "request_slots": 8}, True),
    ({"role": "worker", "copies": 40}, False),
    ({"role": "web", "copies": 40, "database_pooler": True}, False),
])
def test_too_many_connections_are_noticed(monkeypatch, caplog, values, warned):
    monkeypatch.setattr(release, "_is_sqlite", False)
    monkeypatch.setattr(release, "engine", _Database(97))
    monkeypatch.setattr(release, "settings", Settings(
        _env_file=None, **{"request_slots": 30, "import_workers": 3, **values}))
    release.check_connections()
    assert ("NBO_REQUEST_SLOTS" in caplog.text) is warned


# --- What runs where --------------------------------------------------------- #
@pytest.mark.parametrize("role, works", [
    ("all", {"import", "marking", "closing", "metrics", "presence"}),
    ("worker", {"import", "marking", "closing", "metrics", "presence"}),
    ("web", {"presence"}),
])
def test_what_a_role_starts(monkeypatch, SessionFactory, role, works):
    began, ended = set(), set()

    def fake(module, name):
        thread = threading.Thread(target=lambda: None)
        thread.start()
        monkeypatch.setattr(module, "start", lambda _: began.add(name) or thread)
        monkeypatch.setattr(module, "stop", lambda: ended.add(name))

    for module, name in ((worker, "import"), (marking, "marking"), (closing, "closing"),
                         (exam_metrics, "metrics"), (presence, "presence")):
        fake(module, name)
        monkeypatch.setattr(settings, f"{name}_workers", 1)
    monkeypatch.setattr(settings, "role", role)
    background.start(SessionFactory)
    background.stop(SessionFactory)
    assert began == ended == works


def test_the_background_service_shows_no_pages(monkeypatch):
    from app.main import create_app

    monkeypatch.setattr(settings, "role", "worker")
    with TestClient(create_app()) as client:
        assert client.get("/healthz").text == "ok"
        for path in ("/", "/auth/login", "/static/css/app.css", "/admin"):
            assert client.get(path, follow_redirects=False).status_code == 404


# --- Stopping ---------------------------------------------------------------- #
def test_the_last_notes_are_written(monkeypatch, db, SessionFactory):
    monkeypatch.setattr(settings, "presence_workers", 1)
    monkeypatch.setattr(settings, "role", "web")
    presence._counts.clear()
    presence._seen.clear()
    background.start(SessionFactory)
    presence.seen(5, 6)
    presence.count("/survival/attempt/5/sync", 200, 0.1)
    began = time.monotonic()
    background.stop(SessionFactory)
    assert time.monotonic() - began < 3  # it does not wait for the next 15 seconds
    assert db.query(AttemptPresence).one().attempt_id == 5
    assert db.query(SiteMinute).filter_by(kind="save").one().requests == 1


def _task(db) -> ImportTask:
    job = ImportJob(title="x", status=ImportStatus.EXTRACTING)
    db.add(job)
    db.flush()
    task = ImportTask(job_id=job.id, kind=TaskKind.QUESTIONS, spec={})
    db.add(task)
    db.commit()
    return task


def test_import_work_is_given_back(monkeypatch, db, SessionFactory):
    task = _task(db)

    def model():
        # In the middle of a long answer the process is told to stop.
        worker.give_back(SessionFactory)
        with SessionFactory() as other:
            row = other.get(ImportTask, task.id)
            assert (row.status, row.lease_until, row.attempts) == (TaskStatus.WAITING, None, 0)
            assert worker._take(other)[0] == task.id  # another process has it at once
        return {"questions": []}

    monkeypatch.setattr(worker, "_prepare", lambda db, task: model)
    assert worker.run_one(SessionFactory) is True
    db.expire_all()
    assert (task.status, task.result, task.attempts) == (TaskStatus.RUNNING, None, 1)  # theirs, not ours
    assert worker._held == {}


def test_giving_back_leaves_work_alone_that_others_have(db, SessionFactory):
    task = _task(db)
    with SessionFactory() as other:
        _, lease = worker._take(other)
    worker._held[task.id] = lease - timedelta(seconds=1)
    try:
        worker.give_back(SessionFactory)
    finally:
        worker._held.clear()
    db.expire_all()
    assert (task.status, task.lease_until) == (TaskStatus.RUNNING, lease)


def test_closing_an_exam_goes_on_in_another_process(monkeypatch, db):
    exam = make_exam(db, [make_question(db)])
    monkeypatch.setattr(settings, "closing_workers", 1)
    job = closing.request(db, exam, False, None)
    db.commit()
    real = marking.mark_exam

    def told_to_stop(*args):
        closing._stop.set()
        return real(*args)

    monkeypatch.setattr(marking, "mark_exam", told_to_stop)
    try:
        assert closing.close_next(db) is True
    finally:
        closing._stop.clear()
    db.refresh(job)
    assert (job.finished_at, job.lease_until, job.tries, job.error) == (None, None, 0, None)
    monkeypatch.setattr(marking, "mark_exam", real)
    assert closing.close_next(db) is True  # at once, not after five minutes
    db.expire_all()
    assert db.query(ExamClosing).one().finished_at is not None


# --- A background service that is not there ---------------------------------- #
def test_an_alarm_if_nobody_does_the_background_work(monkeypatch, db):
    exam = make_exam(db, [make_question(db)])
    exam_engine.start_attempt(db, make_user(db), exam, ip="1.1.1.1", fingerprint=None)
    db.add(AttemptPresence(attempt_id=1, exam_id=exam.id, seen_at=utcnow()))
    db.commit()
    presence.tick(db, works=False, up=10)  # everything has only just started
    assert db.query(ExamAlert).count() == 0
    presence.tick(db, works=False)
    assert [a.kind for a in db.query(ExamAlert)] == ["worker"]
    db.query(ExamAlert).delete()
    db.commit()

    presence.tick(db, works=True)
    presence.tick(db, works=True)
    assert db.query(SiteMinute).filter_by(kind="worker").count() in (1, 2)  # once a minute
    presence.tick(db, works=False)
    assert db.query(ExamAlert).count() == 0
    db.query(SiteMinute).update({"minute": utcnow() - timedelta(minutes=5)})
    db.commit()
    assert presence.worker_missing(db)


def test_the_alarm_has_words():
    texts = {translate("live.alert.worker", locale) for locale in settings.locales}
    assert len(texts) == 3 and "live.alert.worker" not in texts


# --- What one process remembers ---------------------------------------------- #
@pytest.fixture()
def exam(db):
    return make_exam(db, [make_question(db), make_question(db)], slug="round-1")


def _added_elsewhere(db, exam):
    """A question put on the paper through another copy: `forget` is not called in this one."""
    more = make_question(db, stem="Added elsewhere")
    db.add(ExamQuestion(exam_id=exam.id, question_id=more.id, order=9, points=1.0))
    db.commit()


def test_a_question_added_through_another_copy(monkeypatch, db, exam):
    paper.questions(db, exam, "en")
    assert len(paper.outline(db, exam)) == 2
    _added_elsewhere(db, exam)
    assert len(paper.outline(db, exam)) == 2  # for a few seconds
    later = time.monotonic() + paper.OUTLINE_SECONDS + 1
    monkeypatch.setattr(paper.time, "monotonic", lambda: later)
    assert len(paper.outline(db, exam)) == 3
    import gzip
    assert b"Added elsewhere" in gzip.decompress(paper.questions(db, exam, "en"))  # not after a minute


def test_a_student_gets_every_question_of_their_order(client, db, exam):
    """They started in a copy that knows of the new question; this one does not yet."""
    user = make_user(db)
    paper.questions(db, exam, "en")
    old = dict(paper._outlines.kept)
    _added_elsewhere(db, exam)
    paper._outlines.kept.clear()
    sign_in(client, user)
    address = client.post("/survival/round-1/start", follow_redirects=False).headers["location"]
    paper._outlines.kept.update(old)
    page = client.get(address + "?lang=en")
    data = json.loads(page.text.split('id="exam-data">')[1].split("</script>")[0])
    questions = client.get(f"{address}/paper?lang=en").json()["questions"]
    assert {str(entry["eq"]) for entry in data["order"]} == set(questions) and len(questions) == 3


# --- The load test ----------------------------------------------------------- #
def test_the_balancer_goes_round_a_copy_that_is_down():
    async def go():
        async def copy(name):
            async def answer(reader, writer):
                await reader.readline()
                writer.write(name)
                writer.close()
            server = await asyncio.start_server(answer, "127.0.0.1", 0)
            return server, server.sockets[0].getsockname()[1]

        async def ask(port):
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"hello\n")
            answer = await reader.read()
            writer.close()
            return answer

        (a, port_a), (b, port_b) = await copy(b"a"), await copy(b"b")
        front = await asyncio.start_server(Balancer([port_a, port_b]).serve, "127.0.0.1", 0)
        port = front.sockets[0].getsockname()[1]
        both = [await ask(port) for _ in range(4)]
        a.close()
        one = [await ask(port) for _ in range(4)]
        b.close()
        none = await ask(port)
        front.close()
        return both, one, none

    both, one, none = asyncio.run(go())
    assert sorted(both) == [b"a", b"a", b"b", b"b"] and one == [b"b"] * 4 and b" 502 " in none


@pytest.mark.parametrize("problem, passed", [("RemoteProtocolError", True), ("500", False), ("503", False)])
def test_broken_connections_count_only_if_no_copy_was_stopped(problem, passed):
    log = Log()
    log.request("save answer", 0.1, problem)
    log.waited("from an answer to it being safe", 0.1)
    part = {"requests": dict(log.requests), "waits": dict(log.waits), "late": [0.0],
            "outcomes": {"submitted": 1}, "lost": 0, "unchecked": 0}
    result = summarise([part], 1, 1, broken_is_fine=True)
    assert result["passed"] is passed and problem in as_text(result, "about")
    assert summarise([part], 1, 1)["passed"] is False
