"""Checking a paper before it is published, and its preview (issue 76)."""
from __future__ import annotations

import json
import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import event

from app.config import settings
from app.db import utcnow
from app.models.attempt import Attempt, AttemptEvent
from app.models.content import Figure, FigureTranslation
from app.models.enums import ExamMode, ExamStatus, QuestionStatus, QuestionType, Role
from app.models.exam import Exam, ExamHelper
from app.models.media import MediaFile
from app.models.security import AuditLog
from app.services import readiness
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in

ALL = ["ru", "ky", "en"]


@pytest.fixture()
def topic(db):
    return make_topic(db)


@pytest.fixture()
def maker(db):
    return make_user(db, "maker", role=Role.REVIEWER)


def good(db, topic, n=0, **kwargs):
    question = make_question(db, topic=topic, stem=f"Good stem {n}")
    question.review_locales = ALL
    for key, value in kwargs.items():
        setattr(question, key, value)
    db.commit()
    return question


def draft(db, questions, maker, **kwargs):
    kwargs = {"status": ExamStatus.DRAFT, "owner_id": maker.id, "opens_at": utcnow() + timedelta(days=1),
              "closes_at": utcnow() + timedelta(days=1, hours=3), "duration_minutes": 9 * max(1, len(questions)),
              } | kwargs
    return make_exam(db, questions, **kwargs)


def kinds(db, exam) -> tuple[set, set]:
    db.commit()
    report = readiness.check(db, exam)
    return {p.kind for p in report.blocking}, {p.kind for p in report.warnings}


def blank(question, locale, statements=False):
    if statements:
        for s in question.statements[1:3]:
            next(t for t in s.translations if t.locale == locale).text = "  "
    else:
        next(t for t in question.translations if t.locale == locale).stem = " "


def add_figure(db, question, own=(), captions=(), stored=True):
    path = f"figures/{question.id}/plain.png"
    figure = Figure(question_id=question.id, path=path)
    for loc in ALL:
        figure.translations.append(FigureTranslation(
            locale=loc, caption="Caption" if loc in captions else None,
            path=f"figures/{question.id}/{loc}.png" if loc in own else None))
    db.add(figure)
    if stored:
        for p in [path, *(f"figures/{question.id}/{loc}.png" for loc in own)]:
            db.add(MediaFile(path=p, mime_type="image/png", size=1, data=b"x"))
    db.commit()
    db.refresh(question)
    return figure


# --------------------------------------------------------------------------- #
# What is found
# --------------------------------------------------------------------------- #
def test_a_good_paper_has_no_problems(db, topic, maker):
    exam = draft(db, [good(db, topic, n) for n in range(3)], maker)
    assert kinds(db, exam) == (set(), set())


def _set(**values):
    def change(db, q):
        for key, value in values.items():
            setattr(q, key, value)
    return change


def _all_false(db, q):
    for s in q.statements:
        s.is_true = False


BLOCKING = {
    "not approved": (_set(status=QuestionStatus.IN_REVIEW), "not_approved"),
    "retired": (_set(status=QuestionStatus.RETIRED), "not_approved"),
    "approved in Russian only": (_set(review_locales=["ru"]), "not_approved_in"),
    "no Kyrgyz question": (lambda db, q: blank(q, "ky"), "no_stem"),
    "no Kyrgyz statement": (lambda db, q: blank(q, "ky", statements=True), "no_statement_text"),
    "no answer": (lambda db, q: _set(needs_answer=True)(db, q.statements[1]), "no_answer"),
    "two right options": (_set(question_type=QuestionType.MCQ_SINGLE), "one_right"),
    "no right option": (lambda db, q: (_set(question_type=QuestionType.MCQ_MULTI)(db, q), _all_false(db, q)), "no_right"),
    "no number": (_set(question_type=QuestionType.NUMERIC), "no_value"),
    "a word for a number": (_set(question_type=QuestionType.NUMERIC, answer_spec={"value": "x"}), "no_value"),
    "tolerance": (_set(question_type=QuestionType.NUMERIC, answer_spec={"value": 1, "tolerance": -1}), "bad_tolerance"),
    "no word": (_set(question_type=QuestionType.SHORT_TEXT, answer_spec={"accept": [" "]}), "no_accept"),
    "no file": (lambda db, q: add_figure(db, q, stored=False), "no_picture"),
    "no file in the text": (
        lambda db, q: _set(stem="See ![x](/media/figures/gone.png)")(db, q.translations[0]), "no_picture"),
}


@pytest.mark.parametrize("case", BLOCKING)
def test_what_stops_an_exam(client, db, topic, maker, case):
    """Both ways to publish are refused, and the answer names the question."""
    change, kind = BLOCKING[case]
    fine, bad = good(db, topic, 1), good(db, topic, 2)
    change(db, bad)
    exam = draft(db, [fine, bad], maker)
    report = readiness.check(db, exam)
    assert {p.kind for p in report.blocking} == {kind}
    assert {(p.number, p.question_id) for p in report.blocking} == {(2, bad.id)}

    sign_in(client, maker)
    url = f"/creative/exams/{exam.id}"
    page = client.post(f"{url}/publish?lang=en")
    page = client.get(str(page.url) + "&lang=en").text
    assert "Not published. Correct this first:" in page
    assert re.search(rf'<a href="/creative/questions/{bad.id}"><b>Question 2</b>', page)
    assert "Question 1</b>" not in page
    form = {"title": "Renamed", "mode": "official", "duration_minutes": "18",
            "opens_at": f"{exam.opens_at:%Y-%m-%dT%H:%M}", "closes_at": f"{exam.closes_at:%Y-%m-%dT%H:%M}"}
    for status in ("open", "scheduled"):
        answer = client.post(url, data={**form, "status": status})
        assert "notice=not_ready" in str(answer.url)
    db.expire_all()
    assert exam.status is ExamStatus.DRAFT and exam.title == "Renamed"  # the rest is saved
    assert db.query(AuditLog).filter_by(action="exam_published").count() == 0


def test_a_message_names_the_language_and_the_statements(client, db, topic, maker):
    question = good(db, topic)
    blank(question, "ky", statements=True)
    exam = draft(db, [question], maker)
    sign_in(client, maker)
    for lang, text in {"en": "Кыргызча: no text for B, C.", "ru": "Кыргызча: нет текста у B, C."}.items():
        assert text in client.get(f"/creative/exams/{exam.id}?lang={lang}").text


def test_an_exam_without_questions_or_points(db, topic, maker):
    assert kinds(db, draft(db, [], maker))[0] == {"no_questions"}
    exam = draft(db, [good(db, topic)], maker, slug="b")
    exam.questions[0].points = 0
    assert kinds(db, exam)[0] == {"no_points"}


def test_zero_is_a_right_number(db, topic, maker):
    question = good(db, topic, question_type=QuestionType.NUMERIC, answer_spec={"value": 0})
    assert kinds(db, draft(db, [question], maker)) == (set(), set())


def test_warnings(db, topic, maker):
    questions = [good(db, topic, n) for n in range(8)]
    questions[0].question_type = QuestionType.OPEN_RESPONSE
    questions[1].question_type, questions[1].answer_spec = QuestionType.NUMERIC, {"value": 2.5}
    questions[2].topic_id = None
    questions[3].review_locales = None
    _all_false(db, questions[4])
    next(t for t in questions[5].translations if t.locale == "ru").title = "Only in Russian"
    add_figure(db, questions[6], captions=["en"])
    add_figure(db, questions[7], own=["ru"])
    exam = draft(db, questions, maker, title_i18n={"ru": "Экзамен"})
    db.commit()
    report = readiness.check(db, exam)
    assert not report.blocking
    assert {(p.number, p.kind) for p in report.warnings} == {
        (None, "no_title"), (1, "open_answer"), (2, "no_tolerance"), (3, "no_topic"), (4, "languages_unknown"),
        (5, "same_truth"), (6, "less_text"), (7, "no_caption"), (8, "figure_not_translated")}


def test_a_figure_translated_into_all_but_its_own_language_is_fine(db, topic, maker):
    question = good(db, topic)
    add_figure(db, question, own=["ru", "ky"], captions=ALL)
    assert kinds(db, draft(db, [question], maker)) == (set(), set())


def test_the_same_question_twice(db, topic, maker):
    questions = [good(db, topic, 1), good(db, topic, 2), good(db, topic, 1)]
    report = readiness.check(db, draft(db, questions, maker))
    assert [(p.number, p.kind, p.values) for p in report.problems] == [
        (1, "twin", {"numbers": "3"}), (3, "twin", {"numbers": "1"})]


def test_dates(db, topic, maker):
    exam = draft(db, [good(db, topic)], maker, duration_minutes=9)
    now = utcnow()
    hours = lambda n: now + timedelta(hours=n)  # noqa: E731
    for opens, closes, expected in [
        (hours(2), hours(1), ({"closes_before_opening"}, set())),
        (hours(-3), hours(-1), ({"already_over"}, set())),
        (hours(1), hours(1.1), ({"window_short"}, set())),
        (hours(-1), hours(0.1), (set(), {"opens_now", "little_left"})),
        (None, None, (set(), {"opens_now", "no_end"})),
    ]:
        exam.opens_at, exam.closes_at = opens, closes
        assert kinds(db, exam) == expected
    exam.opens_at, exam.closes_at, exam.results_visible_at = hours(1), hours(3), hours(2)
    assert kinds(db, exam) == (set(), {"results_early"})
    # An exam that is running is not told that it has begun, or that it is over.
    exam.results_visible_at, exam.status = None, ExamStatus.OPEN
    for opens, closes in [(hours(-1), hours(0.1)), (hours(-3), hours(-1)), (None, hours(0.1))]:
        exam.opens_at, exam.closes_at = opens, closes
        assert kinds(db, exam) == (set(), set())


def test_the_time(db, topic, maker):
    question = good(db, topic)  # three minutes, as every question has at first
    exam = draft(db, [question], maker, duration_minutes=3)
    assert kinds(db, exam) == (set(), set())
    exam.duration_minutes = 2
    assert kinds(db, exam) == (set(), {"time_short"})
    exam.duration_minutes = 10
    assert kinds(db, exam) == (set(), {"time_long"})
    exam.duration_minutes = 9
    question.translations[0].stem = "word " * 500
    assert kinds(db, exam) == (set(), {"time_reading"})


# --------------------------------------------------------------------------- #
# Languages
# --------------------------------------------------------------------------- #
def test_an_exam_for_one_language(client, db, topic, maker):
    question = good(db, topic, review_locales=["en"])
    blank(question, "ky")
    blank(question, "ru")
    exam = draft(db, [question], maker)
    assert kinds(db, exam)[0] == {"no_stem"}
    sign_in(client, maker)
    url = f"/creative/exams/{exam.id}"
    form = {"title": "x", "mode": "mock", "status": "draft", "duration_minutes": "9"}
    client.post(url, data={**form, "languages_shown": "1", "languages": ["en"]})
    db.expire_all()
    assert exam.languages == ["en"] and not kinds(db, exam)[0]
    client.post(url, data=form)  # a form from before does not change it
    db.expire_all()
    assert exam.languages == ["en"]
    client.post(f"{url}/publish")
    db.expire_all()
    assert exam.status is ExamStatus.OPEN
    assert db.query(AuditLog).filter_by(action="exam_published").one().payload["languages"] == ["en"]
    for chosen in ([], ALL, ["xx"]):  # none would check nothing
        client.post(url, data={**form, "status": "open", "languages_shown": "1", "languages": chosen})
        db.expire_all()
        assert readiness.languages(exam) == list(settings.locales)


# --------------------------------------------------------------------------- #
# Exams that students can already see
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", [ExamStatus.OPEN, ExamStatus.SCHEDULED])
def test_a_published_exam_stays_open_and_shows_its_problems(client, db, topic, maker, status):
    question = good(db, topic)
    exam = draft(db, [question], maker, status=status)
    sign_in(client, maker)
    url = f"/creative/exams/{exam.id}"
    assert 'id="ready" class="flash flash-success"' in client.get(url).text
    blank(question, "ky")
    question.status = QuestionStatus.CHANGES_REQUESTED
    db.commit()
    page = client.get(f"{url}?lang=en").text
    assert "already published but has mistakes" in page and "No question text: Кыргызча." in page
    form = {"title": "Renamed", "mode": "official", "status": status.value, "duration_minutes": "9"}
    assert "notice" not in str(client.post(url, data=form).url)
    client.post(url, data={**form, "status": "open"})
    assert "notice" not in str(client.post(f"{url}/publish").url)
    db.expire_all()
    assert exam.status is ExamStatus.OPEN and exam.title == "Renamed"
    # Once taken back, it has to be ready again.
    client.post(url, data={**form, "status": "draft"})
    client.post(url, data={**form, "status": "open"})
    db.expire_all()
    assert exam.status is ExamStatus.DRAFT


def test_a_closed_exam_is_not_judged_but_not_reopened_either(client, db, topic, maker):
    question = good(db, topic, status=QuestionStatus.DRAFT)
    exam = draft(db, [question], maker, status=ExamStatus.CLOSED)
    sign_in(client, maker)
    url = f"/creative/exams/{exam.id}"
    assert 'id="ready"' not in client.get(url).text
    page = client.post(url, data={"title": "x", "mode": "official", "status": "open"}).text
    assert 'id="ready" class="flash flash-error"' in page
    db.expire_all()
    assert exam.status is ExamStatus.CLOSED


# --------------------------------------------------------------------------- #
# Practice sets
# --------------------------------------------------------------------------- #
def test_practice_sets_work_as_before(client, db, topic, maker):
    question = good(db, topic, review_locales=["ru"], open_for_practice=True)
    blank(question, "ky")
    db.commit()
    sign_in(client, make_user(db))
    assert "/survival/attempt/" in str(client.post("/practice/start", data={"count": "3"}).url)
    exam = db.query(Exam).one()
    assert exam.mode is ExamMode.PRACTICE and exam.status is ExamStatus.OPEN
    own = draft(db, [question], maker, slug="own", mode=ExamMode.PRACTICE)
    assert kinds(db, own) == (set(), {"no_stem", "not_approved_in"})
    question.statements[0].needs_answer = True
    assert kinds(db, own)[0] == {"no_answer"}
    question.statements[0].needs_answer = False
    for loc in ALL:
        blank(question, loc)
    assert kinds(db, own)[0] == {"no_stem"}


def test_an_open_practice_set_does_not_become_an_exam_unchecked(client, db, topic, maker):
    question = good(db, topic, review_locales=["ru"])
    exam = draft(db, [question], maker, mode=ExamMode.PRACTICE, status=ExamStatus.OPEN)
    sign_in(client, maker)
    change = {"title": "x", "mode": "official", "status": "open"}
    answer = client.post(f"/creative/exams/{exam.id}?lang=en", data=change)
    assert answer.status_code == 409 and "Set its status to draft first" in answer.text
    db.expire_all()
    assert exam.mode is ExamMode.PRACTICE and exam.status is ExamStatus.OPEN
    question.review_locales = ALL
    db.commit()
    assert client.post(f"/creative/exams/{exam.id}", data=change).status_code == 200


# --------------------------------------------------------------------------- #
# Who sees what, and how fast
# --------------------------------------------------------------------------- #
def test_a_link_only_for_those_who_may_open_the_question(client, db, topic):
    """An author who made the exam works on it, but edits only their own questions."""
    author = make_user(db, "author", role=Role.AUTHOR)
    own, foreign = good(db, topic, 1, author_id=author.id), good(db, topic, 2)
    for question in (own, foreign):
        blank(question, "ky")
    exam = draft(db, [own, foreign], author)
    sign_in(client, author)
    page = client.get(f"/creative/exams/{exam.id}?lang=en").text
    ready = page[page.index('id="ready"'):page.index("</section>")]
    assert f'href="/creative/questions/{own.id}"' in ready and "<b>Question 2</b>" in ready
    assert f'href="/creative/questions/{foreign.id}"' not in ready and "stem" not in ready
    exam.questions_released_at, exam.status = utcnow(), ExamStatus.DRAFT
    db.commit()
    sign_in(client, make_user(db, "other", role=Role.REVIEWER))
    assert 'id="ready"' not in client.get(f"/creative/exams/{exam.id}").text  # reads it, nothing more


def test_the_check_does_not_ask_for_each_question(db, topic, maker):
    counts = {}
    for size in (5, 60):
        questions = [good(db, topic, n) for n in range(size)]
        for question in questions:
            add_figure(db, question, captions=ALL)
        exam_id = draft(db, questions, maker, slug=f"e{size}", closes_at=utcnow() + timedelta(days=9)).id
        db.expunge_all()
        seen = []
        tick = lambda *args: seen.append(args[2])  # noqa: E731
        exam = db.get(Exam, exam_id)
        event.listen(db.get_bind(), "before_cursor_execute", tick)
        assert not readiness.check(db, exam).problems
        event.remove(db.get_bind(), "before_cursor_execute", tick)
        counts[size] = len(seen)
    assert counts[5] == counts[60] <= 10, counts


def test_equal_orders_are_numbered_as_on_the_paper(db, topic, maker):
    """Taking a question off and adding another one can give two the same order."""
    questions = [good(db, topic, n) for n in range(4)]
    exam = draft(db, questions, maker)
    for eq in exam.questions:
        eq.order = 1
    db.commit()
    db.expire_all()
    from app.services import paper
    assert [eq.id for eq in exam.questions] == [e.eq for e in paper.outline(db, exam)]


# --------------------------------------------------------------------------- #
# The preview
# --------------------------------------------------------------------------- #
def test_the_preview_shows_what_students_get(client, db, topic, maker):
    questions = [good(db, topic, n) for n in range(4)]
    questions[1].question_type, questions[1].statements[0].is_true = QuestionType.MCQ_SINGLE, False
    questions[2].question_type, questions[2].answer_spec = QuestionType.NUMERIC, {"value": 98765.25, "tolerance": 1}
    questions[3].question_type, questions[3].answer_spec = QuestionType.SHORT_TEXT, {"accept": ["mitochondrion"]}
    next(t for t in questions[0].translations if t.locale == "ky").stem = "Кыргызча суроо"
    exam = draft(db, questions, maker, anticheat_policy={"require_fullscreen": True})
    base = f"/creative/exams/{exam.id}/preview"
    sign_in(client, maker)
    outside = client.get(f"{base}?paper_lang=ky")
    assert f'src="{base}/page?lang=ky"' in outside.text
    page = client.get(f"{base}/page?lang=ky")
    data = json.loads(re.search(r'id="exam-data">(.*?)</script>', page.text, re.S)[1])
    shown = client.get(data["paper"])
    assert "Кыргызча суроо" in shown.text
    for answer in (outside, page, shown):
        assert answer.headers["cache-control"] == "no-store"
        for word in ("is_true", "Because", "98765", "mitochondrion"):
            assert word not in answer.text
    assert "/static/js/preview.js" in page.text and 'role="note"' in page.text
    assert "fullscreen-gate" not in page.text and "/survival/attempt" not in page.text
    assert [e["eq"] for e in data["order"]] == [eq.id for eq in exam.questions]

    for table in (Attempt, AttemptEvent):
        assert db.query(table).count() == 0

    # The same as in the exam, byte for byte.
    client.post(f"/creative/exams/{exam.id}/publish")
    exam.opens_at = utcnow() - timedelta(minutes=10)
    db.commit()
    client.cookies.clear()
    sign_in(client, make_user(db))
    start = client.post(f"/survival/{exam.slug}/start", follow_redirects=False)
    student = client.get(start.headers["location"] + "?lang=ky").text
    paper_url = json.loads(re.search(r'id="exam-data">(.*?)</script>', student, re.S)[1])["paper"]
    assert client.get(paper_url).json() == shown.json()
    assert "preview" not in student and "fullscreen-gate" in student


def test_only_people_who_work_on_the_exam_see_the_preview(client, db, topic, maker):
    exam = draft(db, [good(db, topic)], maker)
    helper = make_user(db, "helper", role=Role.AUTHOR)
    db.add(ExamHelper(exam_id=exam.id, user_id=helper.id))
    db.commit()
    urls = [f"/creative/exams/{exam.id}/preview{part}" for part in ("", "/page", "/paper")]
    expected = {maker: 200, helper: 200, make_user(db, "boss", role=Role.ADMIN): 200,
                make_user(db, "other", role=Role.REVIEWER): 403, make_user(db, "student"): 403}
    for user, status in expected.items():
        sign_in(client, user)
        assert {client.get(url).status_code for url in urls} == {status}
    rows = db.query(AuditLog).filter_by(action="reserved_opened", entity_type="exam", entity_id=exam.id)
    assert sorted(r.actor_id for r in rows) == sorted(u.id for u, s in expected.items() if s == 200)
    client.cookies.clear()
    for url in urls:
        assert "Good stem" not in client.get(url).text


def test_the_preview_does_not_show_what_another_exam_reserves(client, db, topic):
    """The first exam gave its question back; since then it is on a paper of other people."""
    author = make_user(db, "author", role=Role.AUTHOR)
    boss = make_user(db, "boss", role=Role.ADMIN)
    question = good(db, topic)
    old = draft(db, [question], author, slug="old", status=ExamStatus.CLOSED, questions_released_at=utcnow())
    urls = [f"/creative/exams/{old.id}/preview{part}" for part in ("", "/page", "/paper")]
    sign_in(client, author)
    assert {client.get(url).status_code for url in urls} == {200}
    draft(db, [question], boss, slug="new")
    for url in urls:
        answer = client.get(url)
        assert answer.status_code == 403 and "Good stem" not in answer.text
    sign_in(client, boss)
    assert client.get(urls[2]).status_code == 200
    rows = db.query(AuditLog).filter_by(action="reserved_opened").all()
    assert [(r.actor_id, r.entity_type, r.entity_id) for r in rows] == [(boss.id, "question", question.id)]


def test_a_correction_is_in_the_preview_at_once(client, db, topic, maker):
    question = good(db, topic)
    exam = draft(db, [question], maker)
    sign_in(client, maker)
    url = f"/creative/exams/{exam.id}/preview/paper?lang=en"
    client.get(url)
    question.translations[0].stem = "Corrected"  # in another process
    db.commit()
    assert "Corrected" in client.get(url).text


def test_every_kind_of_problem_has_a_text():
    source = Path(readiness.__file__).read_text(encoding="utf-8")
    found = set(re.findall(r'(?:Problem|add)\("(\w+)"|append\(\("(\w+)"', source))
    names = {a or b for a, b in found}
    assert len(names) > 25
    for locale in settings.locales:
        texts = json.loads((Path("app/locales") / f"{locale}.json").read_text(encoding="utf-8"))
        assert not [n for n in names if not texts.get(f"ready.{n}")]
