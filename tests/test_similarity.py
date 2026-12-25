"""Students with the same answers are found, and nobody else (issue 84)."""
from __future__ import annotations

import random
from datetime import timedelta

import numpy as np
import pytest

from app.config import settings
from app.db import utcnow
from app.models.analytics import ExamClosing
from app.models.attempt import Attempt, AttemptAnswer, AttemptEvent
from app.models.enums import (
    AttemptStatus, EventKind, ExamMode, ExamStatus, FlagSeverity, FlagStatus, QuestionType, Role,
)
from app.models.security import CheatFlag
from app.models.user import User
from app.services import closing, comparing, exam_engine
from app.services.anticheat import raise_flag, recompute_risk
from app.services.similarity import Comparison, Item, compare
from loadtest.similarity import make_exam as imitate
from loadtest.similarity import plant
from tests.conftest import make_exam, make_question, make_topic, make_user, sign_in


# --- The arithmetic, on imitated exams --------------------------------------- #
def look(codes, items, *places):
    return compare(codes, items, np.arange(len(codes)), list(places))


def found(result):
    return {(p.a, p.b) for p in result.pairs}


@pytest.mark.parametrize("paper", ["true/false", "easy", "hard", "mixed", "choices"])
def test_nobody_is_named_when_nobody_copied(paper):
    codes, items, _, school = imitate(1500, paper, seed=11)
    result = look(codes, items, school)
    assert result.compared == 1500 * 1499 // 2
    assert result.found <= 1  # chance is allowed one now and then; the limit is 1 exam in 10


def test_copied_papers_are_found():
    codes, items, question, school = imitate(1500, "true/false", seed=11)
    planted = plant(codes, question, school, 40, 20, near=False)
    pairs = found(look(codes, items, school))
    assert len(pairs & planted) >= 18 and len(pairs - planted) <= 1


def test_a_whole_class_with_one_paper_does_not_hide_itself():
    """Many copies change what looks usual, among people of that ability and in that school."""
    codes, items, _, school = imitate(3000, "true/false", seed=11)
    rng = np.random.default_rng(1)
    group = rng.permutation(3000)[:40]
    for row in group[1:]:
        kept = rng.random(codes.shape[1]) < 0.97
        codes[row, kept] = codes[group[0], kept]
    school[group] = school.max() + 1
    pairs = found(look(codes, items, school))
    inside = {p for p in pairs if set(p) <= set(group.tolist())}
    assert len(inside) == 40 * 39 // 2 and len(pairs - inside) <= 1


def test_two_perfect_papers_and_two_empty_ones_are_nothing_special():
    codes, items, _, _ = imitate(1000, "easy", seed=5)
    right = np.array([item.right for item in items])
    codes[:30] = right
    codes[30:40] = -1
    codes[40:60, 15:] = -1  # gave up early
    # The same two hardest statements wrong in two papers that are otherwise perfect.
    hardest = np.argsort((codes == right).mean(0))[:2]
    codes[np.ix_([0, 1], hardest)] = 1 - right[hardest]
    pairs = found(look(codes, items))
    assert not {p for p in pairs if min(p) < 60}


def test_a_shared_school_is_no_sign_by_itself_but_lowers_the_limit():
    codes, items, question, _ = imitate(1500, "true/false", seed=11, plain=True)
    everyone_apart = look(codes, items)
    groups = np.arange(1500) // 5
    together = look(codes, items, groups)
    assert together.near_limit < everyone_apart.limit - 0.5
    assert everyone_apart.found == together.found == 0


def test_two_sittings_of_one_person_are_not_compared():
    codes, items, _, _ = imitate(300, "true/false", seed=3)
    codes[1] = codes[0]
    people = np.arange(300)
    assert (0, 1) in found(compare(codes, items, people, []))
    people[1] = 0
    assert (0, 1) not in found(compare(codes, items, people, []))


def test_what_is_told_about_a_pair():
    items = [Item(2, 1), Item(2, 1), Item(4, 0), Item(2, 0, other=True)]
    codes = np.tile(np.array([1, 0, 0, 0], np.int16), (50, 1))
    codes[25:] = [0, 1, 1, 1]
    codes[0], codes[1] = [1, 0, 3, 2], [1, 0, 3, 2]  # 2 is "something else" in the last one
    facts = Comparison(codes, items).facts(0, 1)
    assert (facts["common"], facts["same"], facts["same_wrong"], facts["rare"]) == (4, 3, 2, 1)
    assert facts["agreeing"] == [0, 1, 2] and facts["differing"] == [3]


# --- An exam in the database -------------------------------------------------- #
@pytest.fixture()
def exam(db):
    topic = make_topic(db)
    questions = [make_question(db, topic=topic) for _ in range(12)]
    questions[8].question_type = QuestionType.MCQ_SINGLE
    questions[9].question_type = QuestionType.MCQ_MULTI
    questions[10].question_type = QuestionType.NUMERIC
    questions[10].answer_spec = {"value": 5, "tolerance": 0}
    questions[11].question_type = QuestionType.OPEN_RESPONSE
    db.commit()
    return make_exam(db, questions)


def sit(db, exam, name, rng, like=None, answers=None, **user):
    """A finished and marked sitting, written directly. `like` copies another one."""
    account = User(username=name, email=f"{name}@example.test", full_name=name, password_hash="x",
                   role=Role.PARTICIPANT, **user)
    db.add(account)
    db.flush()
    now = utcnow()
    attempt = Attempt(
        exam_id=exam.id, user_id=account.id, status=AttemptStatus.SUBMITTED, question_order=[],
        started_at=now - timedelta(minutes=50), submitted_at=now, seen_ips=[],
        ip_address=f"8.8.{account.id // 200}.{account.id % 200}")
    theirs = {a.exam_question_id: a.response for a in like.answers} if like else {}
    for eq in exam.questions:
        kind = QuestionType(eq.question.question_type)
        ids = [str(s.id) for s in eq.question.statements]
        if eq.id in theirs:
            response = dict(theirs[eq.id])
        elif kind is QuestionType.TF_BLOCK:
            response = {s: rng.random() < 0.5 for s in ids}
        elif kind is QuestionType.MCQ_SINGLE:
            response = {rng.choice(ids): True}
        elif kind is QuestionType.MCQ_MULTI:
            response = {s: True for s in rng.sample(ids, 2)}
        elif kind is QuestionType.NUMERIC:
            response = {"value": rng.choice([5, 5.0, 7, 8, rng.random()])}
        else:
            response = {"text": "the same words"}
        attempt.answers.append(AttemptAnswer(
            exam_question_id=eq.id, question_id=eq.question_id, max_points=1.0, response=response))
    db.add(attempt)
    db.commit()
    return attempt


@pytest.fixture()
def field(db, exam):
    rng = random.Random(4)
    sittings = [sit(db, exam, f"s{i:02}", rng) for i in range(38)]
    sittings.append(sit(db, exam, "copy", rng, like=sittings[3]))
    return sittings


def flags(db):
    return db.query(CheatFlag).filter_by(rule="same_answers").all()


def test_reading_an_exam(db, exam, field):
    exam_engine.finalise_exam(db, exam, compare=False)
    empty = sit(db, exam, "empty", random.Random(1))
    for answer in empty.answers:
        answer.response = {}
    exam_engine.mark_attempt(db, empty)
    exam_engine.void_attempt(db, field[7], "x")
    field[0].user.school_name, field[1].user.school_name = " School  5", "school 5"
    field[0].ip_address = field[2].ip_address = "8.8.4.4"
    field[4].ip_address = field[5].ip_address = "10.0.0.1"
    db.commit()
    sheet = comparing.read(db, exam)
    assert field[7].id not in sheet.attempts and empty.id not in sheet.attempts
    assert sheet.codes.shape == (38, 32 + 3)  # nothing for the answer a person marks
    row = {int(a): n for n, a in enumerate(sheet.attempts)}
    school, network = sheet.places
    assert school[row[field[0].id]] == school[row[field[1].id]] >= 0 == school[row[field[2].id]] + 1
    assert network[row[field[0].id]] == network[row[field[2].id]] >= 0
    assert network[row[field[4].id]] == -1  # our own proxy says nothing
    by_eq = {a.exam_question_id: a for a in field[3].answers}
    for eq in exam.questions:
        kind, answer = eq.question.question_type, by_eq[eq.id]
        if kind is QuestionType.TF_BLOCK:
            for s in eq.question.statements:
                assert sheet.codes[row[field[3].id], sheet.item_of[eq.id, s.id]] == answer.response[str(s.id)]
        elif kind is not QuestionType.OPEN_RESPONSE:
            item = sheet.item_of[eq.id, None]
            for other in field[:7]:
                theirs = next(a for a in other.answers if a.exam_question_id == eq.id)
                mine, code = sheet.codes[row[field[3].id], item], sheet.codes[row[other.id], item]
                if answer.response == theirs.response and code < sheet.items[item].options:
                    assert mine == code
                elif answer.response != theirs.response and mine < sheet.items[item].options:
                    assert mine != code


def test_a_copied_paper_is_flagged_once_and_nothing_else_happens(db, exam, field):
    for _ in range(2):  # closing it again adds nothing
        report = exam_engine.finalise_exam(db, exam)
        db.commit()
        flag, = flags(db)
    first, copy = field[3], field[-1]
    assert (flag.attempt_id, flag.related_user_id) == (copy.id, first.user_id)
    assert flag.details["same"] == flag.details["common"] == 35 > flag.details["expected"] + 10
    assert flag.details["school"] is flag.details["network"] is False
    assert flag.details["other_attempt_id"] == first.id and flag.details["timed"] == 0
    assert report.comparison == {
        "state": "done", "sittings": 39, "pairs": 39 * 38 // 2, "found": 1, "flagged": 1}
    assert report.flagged_attempts == 1 and copy.is_flagged and not first.is_flagged
    assert copy.status is not AttemptStatus.VOIDED and copy.rank == first.rank


def test_a_decision_is_kept_when_the_exam_is_closed_again(db, exam, field):
    exam_engine.finalise_exam(db, exam)
    flag, = flags(db)
    flag.status = FlagStatus.DISMISSED
    db.commit()
    exam_engine.finalise_exam(db, exam)
    db.commit()
    assert flags(db) == [flag] and flag.status is FlagStatus.DISMISSED
    assert field[-1].risk_score == 0


def answered(db, attempt, offset, step=20_000):
    ms = offset
    for answer in attempt.answers:
        if answer.exam_question.question.question_type is QuestionType.TF_BLOCK:
            for s in answer.exam_question.question.statements:
                ms += step
                db.add(AttemptEvent(
                    attempt_id=attempt.id, kind=EventKind.STATEMENT_ANSWERED, at=utcnow(), client_ms=ms,
                    exam_question_id=answer.exam_question_id, statement_id=s.id, payload={"value": True}))
    db.commit()


def test_times_are_shown_beside_the_answers(db, exam, field):
    first, copy = field[3], field[-1]
    answered(db, first, 0)
    answered(db, copy, 30_000)
    copy.started_at = first.started_at
    db.commit()
    exam_engine.finalise_exam(db, exam)
    details = flags(db)[0].details
    assert (details["timed"], details["close"], details["later"], details["timed_other"]) == (32, 32, 32, 0)


def test_the_pages_say_it_in_words(client, db, exam, field):
    exam_engine.finalise_exam(db, exam)
    old = raise_flag(db, attempt=field[5], user_id=field[5].user_id, exam_id=exam.id,
                     rule="answer_similarity", severity=FlagSeverity.HIGH, message="x",
                     details={"errors_in_common": 7}, related_user_id=field[6].user_id)
    db.commit()
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    for lang in ("en", "ru", "ky"):
        page = client.get(f"/admin/integrity?lang={lang}").text
        assert "same." not in page.replace("same.css", "") and "expected=" not in page
    page = client.get("/admin/integrity?lang=en").text
    assert "The same answer 35 times out of 35" in page and "Innocent explanations" in page
    assert page.index("The same answer 35") < page.index("errors_in_common")
    assert "often took chance for copying" in page and "errors_in_common=7" in page
    for word in ("cheated", "probability"):
        assert word not in page.lower()
    copy, first = field[-1], field[3]
    assert f'href="/admin/attempt/{first.id}"' in client.get(f"/admin/attempt/{copy.id}?lang=en").text
    page = client.get(f"/admin/attempt/{first.id}?lang=en").text
    assert "Also part of a flag of another student" in page and f'href="/admin/attempt/{copy.id}"' in page
    assert "Also part of" not in client.get(f"/admin/attempt/{field[1].id}?lang=en").text

    # Many flags of this kind are one thing, and those of the old check count for nothing.
    for other in field[8:12]:
        raise_flag(db, attempt=copy, user_id=copy.user_id, exam_id=exam.id, rule="same_answers",
                   severity=FlagSeverity.MEDIUM, message="x", related_user_id=other.user_id)
    assert recompute_risk(db, copy) == FlagSeverity(flags(db)[0].severity).score
    assert recompute_risk(db, field[5]) == 0
    old.status = FlagStatus.CONFIRMED
    assert recompute_risk(db, field[5]) == 60


def test_the_queue_is_not_flooded(client, db, exam, field, monkeypatch):
    rng = random.Random(9)
    for n in range(4):
        sit(db, exam, f"more{n}", rng, like=field[3])
    monkeypatch.setattr(comparing, "MOST_FLAGS", 5)
    closing.request(db, exam, False, None)
    db.commit()
    assert len(flags(db)) == 5
    # Everybody of the group is in at least one of them.
    assert len({i for f in flags(db) for i in (f.user_id, f.related_user_id)}) == 6
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    page = client.get(f"/admin/exams/{exam.id}/closing?lang=en").text
    assert "unusually often: 15." in page and "Only this many were flagged" in page


@pytest.mark.parametrize("case, words", [
    ("few", "fewer than 20 sittings"), ("off", "turned off for this exam"),
    ("failed", "could not be compared"), ("old", "Close the exam again to compare")])
def test_the_organiser_is_told_when_nothing_was_compared(client, db, exam, field, monkeypatch, case, words):
    if case == "few":
        db.query(Attempt).filter(Attempt.id > field[17].id).delete()
    elif case == "off":
        exam.anticheat_policy = {"detect_collusion": False}
    elif case == "failed":
        monkeypatch.setattr(comparing.similarity, "compare", lambda *_: 1 / 0)
    db.commit()
    closing.request(db, exam, False, None)
    db.commit()
    job = db.query(ExamClosing).one()
    if case == "old":
        job.report = {"participants": 3, "compared": False}
        db.commit()
    db.expire_all()
    assert exam.status is ExamStatus.CLOSED and job.error is None and field[0].rank
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    assert words in client.get(f"/admin/exams/{exam.id}/closing?lang=en").text
    assert case == "old" or not flags(db)


def test_results_do_not_wait_and_an_interruption_does_no_harm(client, db, exam, field, monkeypatch):
    monkeypatch.setattr(settings, "closing_workers", 1)
    job = closing.request(db, exam, True, None)
    db.commit()

    class SwitchedOff(BaseException):
        pass

    def dies(*_):
        raise SwitchedOff

    real = comparing._write_flags
    monkeypatch.setattr(comparing, "_write_flags", dies)
    with pytest.raises(SwitchedOff):
        closing.close_next(db)
    db.rollback()
    db.expire_all()
    assert exam.status is ExamStatus.CLOSED and field[0].rank and job.finished_at is None
    sign_in(client, make_user(db, "boss", role=Role.ADMIN))
    assert "The results are ready" in client.get(f"/admin/exams/{exam.id}/closing?lang=en").text

    monkeypatch.setattr(comparing, "_write_flags", real)
    job.lease_until = None
    db.commit()
    assert closing.close_next(db) is True
    db.expire_all()
    assert job.finished_at and len(flags(db)) == 1


def test_a_sitting_voided_in_the_meantime_is_not_flagged(db, exam, field, monkeypatch):
    real = comparing.similarity.compare

    def slow(*args):
        result = real(*args)
        db.query(Attempt).filter(Attempt.id == field[3].id).update({"status": AttemptStatus.VOIDED})
        return result

    monkeypatch.setattr(comparing.similarity, "compare", slow)
    assert exam_engine.finalise_exam(db, exam).comparison["flagged"] == 0
    assert not flags(db)


def test_practice_is_not_compared(db, exam):
    exam.mode = ExamMode.PRACTICE
    assert comparing.compare_exam(db, exam) == {"state": "off"}
