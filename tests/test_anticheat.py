"""Exam-integrity rules.

Addresses in these tests are deliberately real public ones. Python treats the
RFC 5737 documentation ranges (192.0.2/24, 198.51.100/24, 203.0.113/24) as
private, and the IP rules skip private addresses by design, so using them here
would make every network test pass vacuously.

The central design tension: a school or a mobile operator shares one public address,
and phones of one model share a fingerprint, so refusing on either would lock out honest
students. These tests pin down that both only leave a note, and that the same browser
used by two accounts is seen but not refused.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.db import utcnow
from app.models.attempt import Attempt
from app.models.enums import AttemptStatus, EventKind, ExamMode, FlagSeverity
from app.models.security import CheatFlag, ExamAccessGrant, IpRecord, UserIpLink
from app.models.user import School
from app.services import anticheat
from app.services.anticheat import (
    check_exam_access,
    handle_event,
    recompute_risk,
    similarity_index,
)
from tests.conftest import make_exam, make_question, make_user


def _sat(db, exam, user, ip, fingerprint, status=AttemptStatus.SUBMITTED, browser=None) -> Attempt:
    attempt = Attempt(
        exam_id=exam.id,
        user_id=user.id,
        status=status,
        started_at=utcnow() - timedelta(minutes=30),
        submitted_at=utcnow(),
        ip_address=ip,
        device_fingerprint=fingerprint,
        browser_mark=browser,
        seen_ips=[ip],
    )
    db.add(attempt)
    db.flush()
    return attempt


def test_first_attempt_is_allowed(db):
    question = make_question(db)
    exam = make_exam(db, [question])
    user = make_user(db)
    assert check_exam_access(db, user, exam, "91.213.10.5", "fp-a").allowed


def test_second_attempt_is_refused_once_the_limit_is_reached(db):
    question = make_question(db)
    exam = make_exam(db, [question], max_attempts=1)
    user = make_user(db)
    _sat(db, exam, user, "91.213.10.5", "fp-a")

    decision = check_exam_access(db, user, exam, "91.213.10.5", "fp-a")
    assert decision.denied
    assert decision.rule == "max_attempts"


def test_a_live_attempt_can_always_be_resumed(db):
    question = make_question(db)
    exam = make_exam(db, [question], max_attempts=1)
    user = make_user(db)
    _sat(db, exam, user, "91.213.10.5", "fp-a", status=AttemptStatus.IN_PROGRESS)

    decision = check_exam_access(db, user, exam, "91.213.10.9", "fp-a")
    assert decision.allowed
    assert decision.rule == "resume"


def test_a_hundred_students_on_one_address_can_all_start(db):
    exam = make_exam(db, [make_question(db)])
    # As stored on exams made before the rule was dropped.
    exam.anticheat_policy = {
        **exam.anticheat_policy, "block_duplicate_ip": True, "ip_account_threshold": 3,
        "block_duplicate_device": True,
    }
    db.flush()
    for index in range(100):
        user = make_user(db, f"pupil{index}")
        assert check_exam_access(db, user, exam, "77.88.55.20", f"fp-{index}").allowed, index
        _sat(db, exam, user, "77.88.55.20", f"fp-{index}")


def test_two_phones_of_one_model_are_two_students(db):
    exam = make_exam(db, [make_question(db)])
    first, second = make_user(db, "first"), make_user(db, "second")
    _sat(db, exam, first, "91.213.10.5", "iphone-13", browser="mark-a")

    decision = check_exam_access(db, second, exam, "77.88.55.7", "iphone-13", "mark-b")
    assert decision.allowed
    assert decision.context["browser_used_by_other"] is False

    attempt = _sat(db, exam, second, "77.88.55.7", "iphone-13", browser="mark-b")
    assert anticheat.analyse_attempt(db, attempt) == []
    assert attempt.risk_score == 0


@pytest.mark.parametrize("school_network, severity", [
    (False, FlagSeverity.HIGH), (True, FlagSeverity.LOW),
])
def test_two_accounts_in_one_browser_are_noticed_not_refused(db, school_network, severity):
    if school_network:
        db.add(School(name="Lyceum", allowlisted_cidrs=["212.42.101.0/24"], is_verified=True))
    exam = make_exam(db, [make_question(db)])
    first, second = make_user(db, "first"), make_user(db, "second")
    _sat(db, exam, first, "212.42.101.17", "pc", browser="mark-a")

    decision = check_exam_access(db, second, exam, "212.42.101.17", "pc", "mark-a")
    assert decision.allowed
    assert decision.context["browser_used_by_other"] is True

    attempt = _sat(db, exam, second, "212.42.101.17", "pc", browser="mark-a")
    flag, = anticheat.analyse_attempt(db, attempt)
    assert (flag.rule, flag.severity, flag.related_user_id) == ("shared_browser", severity, first.id)


def test_admin_grant_gives_another_attempt(db):
    exam = make_exam(db, [make_question(db)], max_attempts=1)
    user = make_user(db)
    _sat(db, exam, user, "91.213.10.5", "fp")
    assert check_exam_access(db, user, exam, "91.213.10.5", "fp").denied

    db.add(ExamAccessGrant(exam_id=exam.id, user_id=user.id, waived_rules=[]))
    db.flush()
    assert check_exam_access(db, user, exam, "91.213.10.5", "fp").allowed


def test_practice_mode_skips_device_and_network_checks(db):
    question = make_question(db)
    exam = make_exam(db, [question], mode=ExamMode.PRACTICE, max_attempts=5)
    first = make_user(db, "first")
    second = make_user(db, "second")
    _sat(db, exam, first, "91.213.10.5", "same-device")

    assert check_exam_access(db, second, exam, "91.213.10.5", "same-device").allowed


def test_blocked_network_is_refused(db):
    question = make_question(db)
    exam = make_exam(db, [question])
    db.add(IpRecord(ip_address="91.213.10.99", is_blocked=True))
    db.flush()

    decision = check_exam_access(db, make_user(db), exam, "91.213.10.99", "fp")
    assert decision.denied
    assert decision.rule == "ip_blocked"


def test_closed_exam_is_refused(db):
    question = make_question(db)
    exam = make_exam(db, [question], closes_at=utcnow() - timedelta(minutes=5))
    decision = check_exam_access(db, make_user(db), exam, "91.213.10.5", "fp")
    assert decision.denied
    assert decision.rule == "exam_closed"


# --------------------------------------------------------------------------- #
# Telemetry and risk
# --------------------------------------------------------------------------- #
def test_repeated_focus_loss_raises_a_flag_and_risk(db):
    question = make_question(db)
    exam = make_exam(db, [question])
    exam.anticheat_policy = {**exam.anticheat_policy, "max_focus_losses": 2}
    db.flush()

    user = make_user(db)
    attempt = _sat(db, exam, user, "91.213.10.5", "fp", status=AttemptStatus.IN_PROGRESS)

    for _ in range(4):
        handle_event(db, attempt, EventKind.WINDOW_BLUR, {}, "91.213.10.5")
        handle_event(db, attempt, EventKind.TAB_HIDDEN, {}, "91.213.10.5")
        handle_event(db, attempt, EventKind.TAB_VISIBLE, {}, "91.213.10.5")
        handle_event(db, attempt, EventKind.WINDOW_FOCUS, {}, "91.213.10.5")

    flags = db.query(CheatFlag).filter(CheatFlag.attempt_id == attempt.id).all()
    assert [f.rule for f in flags] == ["excessive_focus_loss"]
    assert attempt.focus_losses == 4
    assert attempt.risk_score == FlagSeverity.MEDIUM.score
    assert attempt.is_flagged is True


def test_risk_is_capped_and_recomputed_from_open_flags(db):
    question = make_question(db)
    exam = make_exam(db, [question])
    attempt = _sat(db, exam, make_user(db), "91.213.10.5", "fp")

    for rule in ("shared_device", "fast_high_score", "impossible_pace"):
        anticheat.raise_flag(
            db,
            attempt=attempt,
            user_id=attempt.user_id,
            exam_id=exam.id,
            rule=rule,
            severity=FlagSeverity.CRITICAL,
            message=rule,
        )
    assert recompute_risk(db, attempt) == 100

    for flag in db.query(CheatFlag).filter(CheatFlag.attempt_id == attempt.id):
        flag.status = "dismissed"
    db.flush()
    assert recompute_risk(db, attempt) == 0
    assert attempt.is_flagged is False


def test_duplicate_flags_are_merged_not_repeated(db):
    question = make_question(db)
    exam = make_exam(db, [question])
    attempt = _sat(db, exam, make_user(db), "91.213.10.5", "fp")

    for count in (1, 2, 3):
        anticheat.raise_flag(
            db,
            attempt=attempt,
            user_id=attempt.user_id,
            exam_id=exam.id,
            rule="excessive_focus_loss",
            severity=FlagSeverity.MEDIUM,
            message="x",
            details={"count": count},
        )
    flags = db.query(CheatFlag).filter(CheatFlag.attempt_id == attempt.id).all()
    assert len(flags) == 1
    assert flags[0].details["count"] == 3


# --------------------------------------------------------------------------- #
# Collusion
# --------------------------------------------------------------------------- #
def test_similarity_ignores_agreement_on_correct_answers():
    """Two strong candidates agreeing on right answers proves nothing."""
    a = {str(i): (True, True) for i in range(20)}
    b = {str(i): (True, True) for i in range(20)}
    stats = similarity_index(a, b)
    assert stats["errors_in_common"] == 0
    assert stats["index"] == 0.0


def test_similarity_flags_identical_wrong_answers():
    """Matching *errors* are the signal - the Harpp-Hogan index."""
    a = {str(i): (True, False) for i in range(10)}
    b = {str(i): (True, False) for i in range(10)}
    stats = similarity_index(a, b)
    assert stats["errors_in_common"] == 10
    assert stats["differences"] == 0
    assert stats["index"] == 10.0


def test_similarity_index_falls_as_answers_diverge():
    a = {str(i): (True, False) for i in range(10)}
    b = dict(a)
    for i in range(6):
        b[str(i)] = (False, False)  # different answers on six items
    stats = similarity_index(a, b)
    assert stats["errors_in_common"] == 4
    assert stats["differences"] == 6
    assert stats["index"] < 1.0  # below the investigate-by-hand threshold


def test_an_address_and_a_phone_model_count_their_people(db):
    """Written so that a class can sign in at the same moment (see docs/loadtest)."""
    first, second = make_user(db, "first"), make_user(db, "second")
    for user in (first, second, first):
        ip = anticheat.touch_ip(db, "212.42.100.7", user)
        device = anticheat.touch_device(db, "one-model", user)
        db.commit()
    assert (ip.login_count, ip.distinct_user_count, ip.registration_count) == (3, 2, 0)
    assert device.distinct_user_count == 2
    link = db.query(UserIpLink).filter_by(user_id=first.id).one()
    assert link.use_count == 2 and db.query(UserIpLink).count() == 2
    assert anticheat.touch_ip(db, "212.42.100.7", None, is_registration=True).registration_count == 1
