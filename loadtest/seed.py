"""Fill an empty copy of the site with students and one exam.

Refuses any site that does not call itself `loadtest`, and any database that holds
accounts it did not make itself.
"""
from __future__ import annotations

import random
from datetime import timedelta

from sqlalchemy import func, insert, select

from loadtest import LABEL, PASSWORD, SLUG

WORDS = "cell membrane protein enzyme leaf root gene allele species energy water oxygen".split()


def seed(students: int, questions: int, minutes: int, finished: int = 0) -> None:
    from app.config import settings

    if settings.env_label != LABEL:
        raise SystemExit(f"Refused: this is not a load test site (NBO_ENV_LABEL is not '{LABEL}').")

    from app.db import SessionLocal, utcnow
    from app.models.attempt import Attempt, AttemptAnswer
    from app.models.content import (
        Question, QuestionTranslation, Statement, StatementTranslation, Topic, TopicTranslation,
    )
    from app.models.enums import AttemptStatus, ExamMode, ExamStatus, QuestionStatus, QuestionType, Role
    from app.models.exam import Exam, ExamQuestion, ExamSection
    from app.models.user import User
    from app.services.auth import hash_password

    rng = random.Random(1)
    with SessionLocal() as db:
        strangers = db.scalar(select(func.count(User.id)).where(User.username.not_like("load%")))
        if strangers or db.scalar(select(func.count(Exam.id))):
            raise SystemExit("Refused: the database is not empty. Use a new one for each test.")

        topic = Topic(slug="load-test", order=0)
        db.add(topic)
        db.flush()
        db.add(TopicTranslation(topic_id=topic.id, locale="en", name="Load test"))
        now = utcnow()
        exam = Exam(
            slug=SLUG, title="Load test", mode=ExamMode.OFFICIAL, status=ExamStatus.OPEN,
            duration_minutes=minutes, opens_at=now - timedelta(hours=1),
            closes_at=now + timedelta(days=2), max_attempts=1,
        )
        db.add(exam)
        db.flush()
        section = ExamSection(exam_id=exam.id, title="Load test", order=0, topic_id=topic.id)
        db.add(section)
        db.flush()
        paper = []
        for n in range(questions):
            q = Question(
                question_type=QuestionType.TF_BLOCK, status=QuestionStatus.APPROVED,
                topic_id=topic.id, max_points=1.0,
            )
            db.add(q)
            db.flush()
            for locale in ("ru", "ky", "en"):
                db.add(QuestionTranslation(
                    question_id=q.id, locale=locale, stem=" ".join(rng.choices(WORDS, k=90))))
            truths = {}
            for i in range(4):
                s = Statement(question_id=q.id, order=i, label="ABCD"[i], is_true=rng.random() < 0.5)
                db.add(s)
                db.flush()
                truths[s.id] = s.is_true
                for locale in ("ru", "ky", "en"):
                    db.add(StatementTranslation(
                        statement_id=s.id, locale=locale, text=" ".join(rng.choices(WORDS, k=14))))
            eq = ExamQuestion(exam_id=exam.id, section_id=section.id, question_id=q.id, order=n, points=1.0)
            db.add(eq)
            db.flush()
            paper.append((eq.id, q.id, truths))
        db.commit()

        # One password for everybody: hashing 20,000 of them would take 20 minutes.
        password = hash_password(PASSWORD)
        total = students + finished
        for at in range(0, total, 5000):
            db.execute(insert(User), [
                {"email": f"load{i}@example.test", "username": f"load{i}", "full_name": f"Load {i}",
                 "first_name": "Load", "last_name": str(i), "password_hash": password,
                 "role": Role.PARTICIPANT}
                for i in range(at, min(total, at + 5000))
            ])
        db.commit()

        # Sittings that are already over, for work that grows with their number.
        ids = list(db.scalars(
            select(User.id).where(User.username.like("load%")).order_by(User.id).offset(students)))
        for at in range(0, len(ids), 200):
            part = ids[at:at + 200]
            db.execute(insert(Attempt), [
                {"exam_id": exam.id, "user_id": uid, "status": AttemptStatus.SUBMITTED,
                 "started_at": now - timedelta(hours=1), "submitted_at": now, "graded_at": now,
                 "max_score": float(questions), "question_order": [], "seen_ips": [],
                 "raw_score": rng.uniform(0, questions), "questions_answered": questions}
                for uid in part
            ])
            rows = db.execute(select(Attempt.id).where(Attempt.user_id.in_(part))).scalars()
            answers = []
            for attempt_id in rows:
                for eq, q, truths in paper:
                    given = {str(s): (t if rng.random() < 0.6 else not t) for s, t in truths.items()}
                    right = {str(s): given[str(s)] == t for s, t in truths.items()}
                    answers.append({
                        "attempt_id": attempt_id, "exam_question_id": eq, "question_id": q,
                        "response": given, "per_statement_correct": right, "max_points": 1.0,
                        "statement_count": 4, "correct_count": sum(right.values())})
            db.execute(insert(AttemptAnswer), answers)
        db.commit()
    print(f"Seeded {students} students, {finished} finished sittings, {questions} questions.", flush=True)
