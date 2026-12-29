"""Questions of an exam are hidden from everybody who does not work on it (issue 75)."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select

from app.archive.olympiads import IBO
from app.db import utcnow
from app.main import app
from app.models.archive import IboExam, IboQuestion, IboQuestionElement, Olympiad
from app.models.attempt import Attempt
from app.models.content import Figure, FigureTranslation, Question
from app.models.enums import (
    AttemptStatus, ExamMode, ExamStatus, ImportStatus, QuestionStatus, Role,
)
from app.models.exam import Exam, ExamHelper, ExamQuestion
from app.models.imports import ImportJob
from app.models.issue import Issue
from app.models.media import MediaFile
from app.models.security import AuditLog
from app.services import exam_engine, reserved
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in

SECRET = "zqsecret"


@pytest.fixture()
def topic(db):
    return make_topic(db)


@pytest.fixture()
def people(db):
    """A creator and a reviewer named for the exam; an author and a reviewer who are not."""
    return {
        "creator": make_user(db, "creator", role=Role.AUTHOR),
        "writer": make_user(db, "writer", role=Role.AUTHOR),
        "named": make_user(db, "named", role=Role.REVIEWER),
        "author": make_user(db, "author", role=Role.AUTHOR),
        "reviewer": make_user(db, "reviewer", role=Role.REVIEWER),
        "admin": make_user(db, "admin", role=Role.ADMIN),
    }


def secret_question(db, topic, author, **kwargs) -> Question:
    """Every text of it contains the secret word."""
    question = make_question(db, topic=topic, stem=f"{SECRET} stem")
    question.author_id = author.id
    question.source_ref = f"{SECRET} source"
    for tr in question.translations:
        tr.title, tr.general_explanation = f"{SECRET} title", f"{SECRET} why"
    for statement in question.statements:
        for tr in statement.translations:
            tr.text = tr.explanation = f"{SECRET} statement"
    path = f"figures/{question.id}/{SECRET}.png"
    figure = Figure(question_id=question.id, path=path)
    figure.translations.append(FigureTranslation(locale="en", caption=f"{SECRET} caption"))
    db.add_all([figure, MediaFile(path=path, mime_type="image/png", size=1, data=b"x")])
    for key, value in kwargs.items():
        setattr(question, key, value)
    db.commit()
    db.refresh(question)
    return question


def coming_exam(db, questions, people, **kwargs) -> Exam:
    kwargs = {"slug": "coming", "status": ExamStatus.SCHEDULED, "opens_at": utcnow() + timedelta(days=3),
              "closes_at": utcnow() + timedelta(days=4), "owner_id": people["creator"].id} | kwargs
    exam = make_exam(db, questions, **kwargs)
    db.add(ExamHelper(exam_id=exam.id, user_id=people["named"].id))
    db.commit()
    return exam


def reading(client, user, url, **kwargs):
    sign_in(client, user)
    return client.get(url, **kwargs)


# --------------------------------------------------------------------------- #
# Every address of the site
# --------------------------------------------------------------------------- #
def all_routes() -> list[tuple[str, str]]:
    def walk(routes):
        for route in routes:
            if isinstance(route, APIRoute):
                yield from ((method, route.path) for method in sorted(route.methods))
            elif getattr(route, "original_router", None) is not None:  # newer FastAPI
                yield from walk(route.original_router.routes)
    return list(walk(app.routes))


def test_the_walk_finds_the_routes():
    found = all_routes()
    assert len(found) > 100
    assert ("GET", "/creative/questions/{question_id}") in found
    assert ("GET", "/creative/archive/{qid}") in found


@pytest.mark.parametrize("who", ["author", "reviewer", "student"])
@pytest.mark.parametrize("status", [QuestionStatus.APPROVED, QuestionStatus.IN_REVIEW])
def test_no_address_shows_a_reserved_question(client, db, topic, people, who, status):
    """A new address with an unknown kind of parameter fails here until a value for it is added."""
    user = people.get(who) or make_user(db, "student")
    olympiad = db.scalars(select(Olympiad).where(Olympiad.code == IBO)).first() or Olympiad(code=IBO, name="IBO")
    past = IboQuestion(
        exam=IboExam(olympiad=olympiad, year=2015, paper_code="A", title="2015", language="en"), number=1, label="1", language="en",
        elements=[IboQuestionElement(position=0, role="paragraph", text="Past", text_plain="Past", lang="en")],
    )
    db.add(past)
    db.commit()
    question = secret_question(
        db, topic, people["writer"], status=status, archive_question_id=past.id, is_official_ibo=True,
        review_locales=["en"], open_for_practice=True)
    exam = coming_exam(db, [question], people, mode=ExamMode.OFFICIAL)
    # The user has a paper of their own, a student had the question in practice, and an old
    # exam contained it: neither may show it to the staff.
    make_exam(db, [make_question(db, topic=topic)], slug="own", owner_id=user.id,
              status=ExamStatus.DRAFT)
    other = make_user(db, "practising")
    old = make_exam(db, [question], slug="old", mode=ExamMode.PRACTICE, owner_id=other.id)
    attempt = exam_engine.start_attempt(db, other, old, ip="1.1.1.1", fingerprint="f")
    released = make_exam(db, [question], slug="released", status=ExamStatus.CLOSED,
                         questions_released_at=utcnow(), closes_at=utcnow() - timedelta(days=1))
    job = ImportJob(title="Job", status=ImportStatus.PLANNED, uploader_id=user.id)
    issue = Issue(description="Something", reporter_id=user.id)
    db.add_all([job, issue])
    db.commit()

    values = {
        "question_id": [question.id], "figure_id": [question.figures[0].id],
        "statement_id": [question.statements[0].id], "qid": [past.id],
        "exam_id": [exam.id, old.id, released.id],
        "exam_question_id": [exam.questions[0].id], "slug": [exam.slug, old.slug, released.slug],
        "attempt_id": [attempt.id], "user_id": [user.id], "username": [people["writer"].username],
        "job_id": [job.id], "issue_id": [issue.id], "number": [issue.id], "file_id": [1], "index": [0],
        "entry_id": [1], "notice_id": [1],
        "asset_id": [1], "attachment_id": [1], "olympiad_id": [past.exam.olympiad_id],
        "flag_id": [1], "ip_id": [1], "token_id": [1], "path": ["figures/unknown.png"],
    }
    form = {
        "question_id": str(question.id), "question": str(question.id), "action": "close",
        "decision": "request_changes", "locale": "en", "languages": "en", "mode": "practice",
        "status": "draft", "points": "1", "user_id": str(user.id), "title": "Changed", "count": "50",
        "back": "", "code": "NEW", "name": "New", "description": "Text",
    }
    body = {"source": "en", "target": "ru", "fields": {"stem": "text"}, "mode": "translate",
            "from_locale": "en", "to_locale": "ru"}

    seen = []
    for method, template in all_routes():
        names = re.findall(r"\{(\w+)(?::\w+)?\}", template)
        missing = [n for n in names if n not in values]
        assert not missing, f"{template}: say in this test what {missing} may be"
        most = max([len(values[n]) for n in names], default=1)
        for i in range(most):
            url = re.sub(r"\{(\w+)(?::\w+)?\}",
                         lambda m: str(values[m[1]][min(i, len(values[m[1]]) - 1)]), template)
            requests = [{}] if method == "GET" else [{"data": form}, {"json": body}]
            for kwargs in requests:
                sign_in(client, user)
                answer = client.request(method, url, **kwargs)
                seen.append(answer.status_code)
                assert SECRET not in answer.text, f"{method} {url}"
    assert seen.count(200) > 20

    for url in (f"/creative/questions?q={SECRET}", "/creative/questions?templates_only=1",
                "/creative/questions?practice=open", f"/creative/questions?status={status.value}",
                f"/creative/archive?q={SECRET}", "/creative/imports"):
        assert SECRET not in reading(client, user, url).text.replace(f'value="{SECRET}"', "").replace(
            f"q={SECRET}", "")

    # And nothing was changed either.
    db.expire_all()
    question = db.get(Question, question.id)
    assert question.status is status and question.open_for_practice
    assert len(question.statements) == 4 and len(question.figures) == 1
    assert db.query(Question).filter_by(template_of_id=question.id).count() == 0
    exam = db.get(Exam, exam.id)
    assert exam.status is ExamStatus.SCHEDULED and exam.mode is ExamMode.OFFICIAL
    assert [eq.question_id for eq in exam.questions] == [question.id]
    assert db.query(ExamHelper).filter_by(exam_id=exam.id).count() == 1


# --------------------------------------------------------------------------- #
# Who sees it
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("exam_status", [ExamStatus.DRAFT, ExamStatus.SCHEDULED, ExamStatus.OPEN])
def test_those_who_work_on_it_see_it(client, db, topic, people, exam_status):
    question = secret_question(db, topic, people["writer"])
    exam = coming_exam(db, [question], people, status=exam_status)
    url = f"/creative/questions/{question.id}"
    status = {who: reading(client, user, url).status_code for who, user in people.items()}
    # That only the author and reviewers edit a question is an older rule, and stays.
    assert status == {"creator": 403, "writer": 200, "named": 200, "author": 403,
                      "reviewer": 404, "admin": 200}
    listed = {who: SECRET in reading(client, user, "/creative/questions").text
              for who, user in people.items()}
    assert listed == {"creator": True, "writer": True, "named": True, "author": False,
                      "reviewer": False, "admin": True}
    paper = {who: reading(client, user, f"/creative/exams/{exam.id}").status_code
             for who, user in people.items()}
    assert paper == {"creator": 200, "writer": 403, "named": 200, "author": 403,
                     "reviewer": 403, "admin": 200}


def test_a_practice_set_reserves_nothing(client, db, topic, people):
    question = secret_question(db, topic, people["writer"], open_for_practice=True)
    make_exam(db, [question], mode=ExamMode.PRACTICE)
    assert not reserved.held(db, [question.id])
    assert SECRET in reading(client, people["author"], "/creative/questions").text
    assert "No questions are open" not in client.get("/practice?lang=en").text


def test_a_question_on_two_exams_is_free_when_both_are_released(db, topic, people):
    question = secret_question(db, topic, people["writer"])
    first, second = coming_exam(db, [question], people), coming_exam(db, [question], people, slug="b")
    first.questions_released_at = utcnow()
    db.commit()
    assert reserved.held(db, [question.id])
    second.questions_released_at = utcnow()
    db.commit()
    assert not reserved.held(db, [question.id])


def test_the_named_reviewer_approves_it(client, db, topic, people):
    question = secret_question(
        db, topic, people["writer"], status=QuestionStatus.IN_REVIEW, review_locales=["en"])
    coming_exam(db, [question], people, status=ExamStatus.DRAFT)
    assert SECRET not in reading(client, people["reviewer"], "/creative/review").text
    url = f"/creative/questions/{question.id}/review"
    assert client.post(url, data={"decision": "approve"}).status_code == 404
    assert SECRET in reading(client, people["named"], "/creative/review").text
    client.post(url, data={"decision": "approve", "open_for_practice": "1"})
    db.expire_all()
    assert question.status is QuestionStatus.APPROVED and not question.open_for_practice


def test_people_are_named_by_the_creator_or_an_admin(client, db, topic, people):
    question = secret_question(db, topic, people["writer"])
    exam = coming_exam(db, [question], people)
    url = f"/creative/exams/{exam.id}/people"
    add = {"user_id": people["reviewer"].id, "action": "add"}
    for who in ("author", "named"):
        sign_in(client, people[who])
        assert client.post(url, data=add).status_code == 403
    student = make_user(db)
    sign_in(client, people["creator"])
    assert client.post(url, data={"user_id": student.id}).status_code == 404
    for _ in range(2):  # pressed twice
        assert client.post(url, data=add).status_code == 200
    assert "Reviewer" in client.get(f"/creative/exams/{exam.id}").text
    assert db.query(AuditLog).filter_by(action="exam_person_added").count() == 1
    assert reading(client, people["reviewer"], f"/creative/questions/{question.id}").status_code == 200

    sign_in(client, people["admin"])
    client.post(url, data={**add, "action": "remove"})
    assert reading(client, people["reviewer"], f"/creative/questions/{question.id}").status_code == 404


def test_a_reserved_question_is_not_copied(client, db, topic, people):
    question = secret_question(db, topic, people["writer"])
    coming_exam(db, [question], people)
    for who, status in (("writer", 409), ("admin", 409), ("author", 404), ("reviewer", 404)):
        sign_in(client, people[who])
        answer = client.post(f"/creative/questions/{question.id}/clone?lang=en")
        assert answer.status_code == status
        assert ("cannot be copied" in answer.text) is (status == 409)
    assert db.query(Question).count() == 1


# --------------------------------------------------------------------------- #
# Putting a question on a paper
# --------------------------------------------------------------------------- #
def test_an_open_question_leaves_practice_and_the_maker_is_warned(client, db, topic, people):
    original = make_question(db, topic=topic)
    question = secret_question(
        db, topic, people["writer"], open_for_practice=True, template_of_id=original.id)
    student = make_user(db)
    sign_in(client, student)
    client.post("/practice/start", data={"count": "3"})
    client.post("/practice/start", data={"count": "3"})
    practising = [a.id for a in student.attempts]
    exam = make_exam(db, [], status=ExamStatus.DRAFT, owner_id=people["creator"].id)

    sign_in(client, people["creator"])
    page = client.post(f"/creative/exams/{exam.id}/questions/add?lang=en", data={"question_id": question.id})
    page = client.get(page.url.path + "?" + page.url.query.decode() + "&lang=en").text
    assert f"Question #{question.id} was added." in page and "has been closed" in page
    assert "Students who have already had it in practice: 1." in page
    assert f"not reserved: #{original.id}." in page
    db.expire_all()
    assert not question.open_for_practice
    assert db.query(AuditLog).filter_by(action="practice_closed", entity_id=question.id).count() == 1

    sign_in(client, student)
    assert "No questions are open" in client.get("/practice?lang=en").text
    # A set that was already begun goes on.
    assert SECRET in client.get(f"/survival/attempt/{practising[0]}/paper").text


def test_a_question_that_is_somehow_still_open_is_not_offered(client, db, topic, people):
    question = secret_question(db, topic, people["writer"], open_for_practice=True)
    exam = coming_exam(db, [question], people)
    sign_in(client, make_user(db))
    assert "No questions are open" in client.get("/practice?lang=en").text
    assert "No questions are open" in client.post("/practice/start?lang=en").text
    exam.closes_at = utcnow() - timedelta(days=1)  # over, but not released
    db.commit()
    assert "No questions are open" in client.get("/practice?lang=en").text


def test_a_warning_about_past_papers_and_other_exams(client, db, topic, people):
    question = secret_question(db, topic, people["writer"], is_official_ibo=True)
    mock = make_exam(db, [question], slug="mock", title="Spring mock", status=ExamStatus.CLOSED)
    exam_engine.start_attempt(db, make_user(db), mock, ip="1.1.1.1", fingerprint="f")
    exam = coming_exam(db, [question], people)
    page = reading(client, people["creator"], f"/creative/exams/{exam.id}?lang=en").text
    assert "comes from a past paper" in page and "another exam: Spring mock." in page


def test_own_drafts_can_be_reserved_but_not_published(client, db, topic, people):
    draft = secret_question(db, topic, people["creator"], status=QuestionStatus.DRAFT)
    foreign = make_question(db, topic=topic, stem="Foreign draft")
    foreign.status = QuestionStatus.DRAFT
    exam = make_exam(db, [], status=ExamStatus.DRAFT, owner_id=people["creator"].id)
    url = f"/creative/exams/{exam.id}"
    page = reading(client, people["creator"], url).text
    assert SECRET in page and "Foreign draft" not in page
    client.post(f"{url}/questions/add", data={"question_id": draft.id})
    assert reading(client, people["reviewer"], f"/creative/questions/{draft.id}").status_code == 404

    sign_in(client, people["creator"])
    assert "notice=not_approved" in str(client.post(f"{url}/publish").url)
    client.post(url, data={"title": "Exam", "mode": "official", "status": "open"})
    db.expire_all()
    assert exam.status is ExamStatus.DRAFT and exam.mode is ExamMode.OFFICIAL
    draft.status = QuestionStatus.APPROVED
    db.commit()
    client.post(f"{url}/publish")
    db.expire_all()
    assert exam.status is ExamStatus.OPEN


def test_reserved_questions_do_not_get_into_a_practice_set(client, db, topic, people):
    question = secret_question(db, topic, people["writer"])
    exam = coming_exam(db, [question], people)
    own_set = make_exam(db, [], slug="set", mode=ExamMode.PRACTICE, owner_id=people["creator"].id)
    sign_in(client, people["creator"])
    add = client.post(f"/creative/exams/{own_set.id}/questions/add", data={"question_id": question.id})
    assert add.status_code == 409
    second = coming_exam(db, [question], people, slug="second")
    change = {"title": "x", "mode": "practice", "status": "draft"}
    assert client.post(f"/creative/exams/{second.id}", data=change).status_code == 409
    second.questions_released_at = utcnow()
    db.commit()
    assert client.post(f"/creative/exams/{exam.id}", data=change).status_code == 200


# --------------------------------------------------------------------------- #
# After the exam
# --------------------------------------------------------------------------- #
def test_an_admin_releases_the_questions_when_the_exam_is_over(client, db, topic, people):
    question = secret_question(db, topic, people["writer"])
    exam = coming_exam(db, [question], people)
    question.open_for_practice = True
    db.commit()
    url = f"/admin/exams/{exam.id}/release-questions"
    sign_in(client, people["creator"])
    assert client.post(url).status_code == 403
    sign_in(client, people["admin"])
    assert client.post(url).status_code == 409
    assert "disabled" in client.get(f"/admin/exams/{exam.id}/reserved").text

    exam.opens_at, exam.closes_at = utcnow() - timedelta(days=2), utcnow() - timedelta(minutes=1)
    db.commit()
    assert reading(client, people["reviewer"], f"/creative/questions/{question.id}").status_code == 404
    sign_in(client, people["admin"])
    assert f"/admin/exams/{exam.id}/reserved" in client.get("/creative/exams").text
    assert "The questions were released" in client.post(f"{url}?lang=en").text \
        or client.get(f"/admin/exams/{exam.id}/reserved?lang=en").text.count("were released")
    client.post(url)  # pressed twice
    db.expire_all()
    assert db.query(AuditLog).filter_by(action="exam_questions_released").count() == 1
    assert not question.open_for_practice  # not by itself
    assert reading(client, people["reviewer"], f"/creative/questions/{question.id}").status_code == 200
    assert SECRET in reading(client, people["author"], f"/creative/exams/{exam.id}").text
    assert client.post(f"/creative/exams/{exam.id}", data={"title": "x"}).status_code == 403
    client.post(f"/creative/questions/{question.id}/clone")
    assert db.query(Question).count() == 2

    # An exam that is planned again reserves them again.
    sign_in(client, people["creator"])
    client.post(f"/creative/exams/{exam.id}", data={"title": "x", "mode": "mock", "status": "scheduled"})
    db.expire_all()
    assert reserved.held(db, [question.id])


def test_a_released_exam_that_is_open_to_all_stays_released(client, db, topic, people):
    """Like the IBO papers: no end, and the answers at once."""
    question = secret_question(db, topic, people["writer"])
    exam = make_exam(db, [question], mode=ExamMode.MOCK, closes_at=None, owner_id=people["creator"].id,
                     show_feedback_immediately=True, questions_released_at=utcnow())
    sign_in(client, people["creator"])
    form = {"title": "x", "mode": "mock", "status": "open", "show_feedback_immediately": "on"}
    client.post(f"/creative/exams/{exam.id}", data=form)
    db.expire_all()
    assert not reserved.held(db, [question.id])
    client.post(f"/creative/exams/{exam.id}", data={**form, "mode": "official"})
    db.expire_all()
    assert reserved.held(db, [question.id])


def test_an_exam_closed_early_is_not_over_while_somebody_writes(db, topic, people):
    exam = make_exam(db, [make_question(db, topic=topic)])
    attempt = exam_engine.start_attempt(db, make_user(db), exam, ip="1.1.1.1", fingerprint="f")
    exam.status = ExamStatus.CLOSED
    db.commit()
    assert not reserved.is_over(db, exam)
    attempt.status = AttemptStatus.SUBMITTED
    db.commit()
    assert reserved.is_over(db, exam)
    exam.status, exam.closes_at = ExamStatus.DRAFT, utcnow() - timedelta(days=1)
    db.commit()
    assert not reserved.is_over(db, exam)


def test_after_a_sitting_only_an_admin_takes_questions_off(client, db, topic, people):
    question = secret_question(db, topic, people["writer"])
    exam = make_exam(db, [question], owner_id=people["creator"].id)
    exam_engine.start_attempt(db, make_user(db), exam, ip="1.1.1.1", fingerprint="f")
    db.commit()
    remove = f"/creative/exams/{exam.id}/questions/{exam.questions[0].id}/remove"
    sign_in(client, people["creator"])
    assert client.post(remove).status_code == 409
    change = {"title": "x", "mode": "practice", "status": "closed"}
    assert client.post(f"/creative/exams/{exam.id}", data=change).status_code == 409
    sign_in(client, people["admin"])
    assert client.post(remove).status_code == 200
    assert db.query(ExamQuestion).count() == 0


# --------------------------------------------------------------------------- #
# Who has opened it
# --------------------------------------------------------------------------- #
def test_openings_are_recorded_once_a_day_and_shown_to_admins(client, db, topic, people):
    question, free = secret_question(db, topic, people["writer"]), make_question(db, topic=topic)
    exam = coming_exam(db, [question], people)
    opened = lambda: db.query(AuditLog).filter_by(action="reserved_opened")  # noqa: E731
    sign_in(client, people["named"])
    for _ in range(3):
        client.get(f"/creative/questions/{question.id}")
        client.get(f"/creative/questions/{free.id}")
        client.get(f"/creative/exams/{exam.id}")
    assert sorted((r.entity_type, r.entity_id, r.actor_id) for r in opened()) == sorted([
        ("question", question.id, people["named"].id), ("exam", exam.id, people["named"].id)])
    row = opened().first()
    row.once_key = row.once_key.replace(f"{utcnow():%Y-%m-%d}", "2026-01-01")
    db.commit()
    client.get(f"/creative/questions/{question.id}")
    client.get(f"/creative/exams/{exam.id}")
    assert opened().count() == 3
    assert reading(client, people["reviewer"], f"/creative/questions/{question.id}").status_code == 404
    assert opened().count() == 3

    page = reading(client, people["admin"], f"/admin/exams/{exam.id}/reserved?lang=en").text
    assert page.count("@named") == 3 and "Question 1<" in page and "The paper of the exam" in page
    assert reading(client, people["creator"], f"/admin/exams/{exam.id}/reserved").status_code == 403


def test_reading_somebody_elses_sitting_is_recorded(client, db, topic, people):
    exam = make_exam(db, [secret_question(db, topic, people["writer"])])
    attempt = exam_engine.start_attempt(db, make_user(db), exam, ip="1.1.1.1", fingerprint="f")
    db.commit()
    assert SECRET in reading(client, people["admin"], f"/survival/attempt/{attempt.id}/paper").text
    assert db.query(AuditLog).filter_by(action="reserved_opened", entity_type="exam").count() == 1


# --------------------------------------------------------------------------- #
# Students
# --------------------------------------------------------------------------- #
def test_students_sit_and_review_as_before(client, db, topic, people):
    question = secret_question(db, topic, people["writer"])
    exam = make_exam(db, [question], owner_id=people["creator"].id)
    student = make_user(db)
    sign_in(client, student)
    client.post(f"/survival/{exam.slug}/start")
    attempt = student.attempts[0]
    assert SECRET in client.get(f"/survival/attempt/{attempt.id}/paper").text
    client.post(f"/survival/attempt/{attempt.id}/submit")
    result = f"/survival/attempt/{attempt.id}/result"
    assert SECRET not in client.get(result).text
    exam.closes_at = utcnow() - timedelta(minutes=5)
    db.commit()  # long enough for those who started in the first minutes, see Exam.full_time_end
    assert SECRET in client.get(result).text
    assert SECRET in client.get("/stats").text
    assert SECRET in client.get(f"/stats/topic/{topic.slug}").text
    assert db.query(AuditLog).filter_by(action="reserved_opened").count() == 0


def test_an_author_who_sits_the_exam_waits_for_the_answers_like_students(client, db, topic, people):
    exam = make_exam(db, [secret_question(db, topic, people["writer"])], owner_id=people["creator"].id)
    shown = {}
    for who in ("author", "reviewer", "creator"):
        sign_in(client, people[who])
        client.post(f"/survival/{exam.slug}/start", data={"confirm": "1"})  # the same browser
        attempt = db.query(Attempt).filter_by(user_id=people[who].id).one()
        client.post(f"/survival/attempt/{attempt.id}/submit")
        shown[who] = SECRET in client.get(f"/survival/attempt/{attempt.id}/result").text
    assert shown == {"author": False, "reviewer": False, "creator": True}
