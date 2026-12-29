"""Review languages (39), consistent text boxes (36), school and grade (37, 38)."""
from __future__ import annotations

import re
from pathlib import Path

from sqlalchemy import create_engine, select, text

from app.models.enums import QuestionStatus, Role
from app.models.user import School, User
from tests.conftest import make_question, make_topic, make_user, sign_in
from tests.test_archive_papers import _alembic

ALL_SAME = "Every statement has the same answer"


# --------------------------------------------------------------------------- #
# 39: the author chooses which language versions go to review
# --------------------------------------------------------------------------- #
def draft(db, only=("en",), truths=(True, False, True, False)):
    """A draft written only in `only`; the other language rows exist but are blank."""
    question = make_question(db, topic=make_topic(db), truths=truths)
    question.status = QuestionStatus.DRAFT
    for tr in question.translations:
        tr.stem = f"Stem in {tr.locale}" if tr.locale in only else ""
    for statement in question.statements:
        for tr in statement.translations:
            tr.text = f"{statement.label} in {tr.locale}" if tr.locale in only else ""
    author = make_user(db, "writer", role=Role.AUTHOR)
    question.author_id = author.id
    db.commit()
    return question, author


def submit(client, question, languages):
    return client.post(
        f"/creative/questions/{question.id}/submit",
        data={"languages": languages} if languages else {},
        follow_redirects=False,
    )


def checkbox(html, locale):
    return re.search(rf'<input type="checkbox" name="languages" value="{locale}"[^>]*>', html, re.S).group(0)


def test_choice_page_offers_only_complete_languages(client, db):
    question, author = draft(db, only=("en",))
    sign_in(client, author)

    page = client.get(f"/creative/questions/{question.id}/submit").text

    assert "checked" in checkbox(page, "en") and "disabled" not in checkbox(page, "en")
    assert "disabled" in checkbox(page, "ru") and "disabled" in checkbox(page, "ky")


def test_an_english_only_question_can_be_sent(client, db):
    question, author = draft(db, only=("en",))
    sign_in(client, author)

    assert submit(client, question, ["en"]).status_code == 303

    db.refresh(question)
    assert question.status is QuestionStatus.IN_REVIEW
    assert question.review_locales == ["en"]


def test_an_unwritten_language_or_no_language_is_refused(client, db):
    question, author = draft(db, only=("en",))
    sign_in(client, author)

    for languages in (["en", "ru"], []):
        assert submit(client, question, languages).status_code == 400

    db.refresh(question)
    assert question.status is QuestionStatus.DRAFT


def test_all_statements_true_warns_but_does_not_block(client, db):
    question, author = draft(db, only=("en",), truths=(True, True, True, True))
    sign_in(client, author)

    assert ALL_SAME in client.get(f"/creative/questions/{question.id}/submit").text
    assert submit(client, question, ["en"]).status_code == 303

    sign_in(client, make_user(db, "checker", role=Role.REVIEWER))
    queue = client.get("/creative/review?lang=ru").text
    assert ALL_SAME in queue
    assert "Stem in en" in queue and "A in en" in queue  # not blank for a Russian reviewer
    approved = client.post(
        f"/creative/questions/{question.id}/review",
        data={"decision": "approve", "comment": ""}, follow_redirects=False,
    )
    assert approved.status_code == 303
    db.refresh(question)
    assert question.status is QuestionStatus.APPROVED


def test_other_language_readers_see_a_sent_version_not_a_blank_one(db):
    question, _ = draft(db, only=("en",))
    question.status = QuestionStatus.APPROVED
    question.review_locales = ["en"]

    for locale in ("ru", "ky", "en"):
        assert question.tr(locale).stem == "Stem in en"
        assert [s.text(locale) for s in question.statements] == [f"{x} in en" for x in "ABCD"]


def test_a_version_that_was_not_sent_is_not_shown_after_approval(db):
    question, _ = draft(db, only=("en", "ru"))
    question.status = QuestionStatus.APPROVED
    question.review_locales = ["en"]
    assert question.tr("ru").stem == "Stem in en"
    assert question.statements[0].text("ru") == "A in en"

    question.review_locales = ["en", "ru"]
    assert question.tr("ru").stem == "Stem in ru"


def test_a_half_translated_version_falls_back_as_a_whole(db):
    question, _ = draft(db, only=("en",))
    next(t for t in question.translations if t.locale == "ru").stem = "Half done"

    assert question.tr("ru").stem == "Stem in en"
    assert question.statements[0].text("ru") == "A in en"


def test_editor_preview_stays_blank_for_an_unwritten_language(client, db):
    question, author = draft(db, only=("en",))
    sign_in(client, author)

    page = client.get(f"/creative/questions/{question.id}").text

    ky_preview = page.split("(KY)</h2>")[-1].split("(EN)</h2>")[0]
    assert "A in en" not in ky_preview
    assert 'name="then" value="submit"' in page


# --------------------------------------------------------------------------- #
# 36, 37, 38: sign-up form
# --------------------------------------------------------------------------- #
def register(client, **fields):
    data = {
        "email": "pupil@example.test", "username": "pupil", "first_name": "New",
        "last_name": "Pupil", "password": "a-good-long-password",
        "password_confirm": "a-good-long-password", "school": "", "grade": "9",
    }
    data.update(fields)
    return client.post("/auth/register", data=data, follow_redirects=False)


def test_text_boxes_without_a_type_are_styled_like_the_rest():
    css = (Path(__file__).resolve().parent.parent / "app/static/css/app.css").read_text(encoding="utf-8")
    assert 'input:not([type]), input[type="text"]' in css


def test_grade_is_a_list_from_1_to_12_defaulting_to_9(client):
    page = client.get("/auth/register").text
    select_box = page.split('<select id="grade"')[1].split("</select>")[0]
    assert re.findall(r'<option value="(\d+)"', select_box) == [str(n) for n in range(1, 13)]
    assert re.findall(r'<option value="(\d+)" selected', select_box) == ["9"]


def test_chosen_grade_is_kept_when_the_form_is_shown_again(client):
    page = register(client, grade="11", password_confirm="different-password").text
    assert '<option value="11" selected' in page


def test_an_unlisted_school_is_saved_as_written(client, db):
    assert register(client, school="  Gymnasium   No. 5 ").status_code == 303

    user = db.scalars(select(User).where(User.username == "pupil")).one()
    assert user.school_id is None and user.school_name == "Gymnasium No. 5"
    assert db.scalars(select(School)).all() == []  # typing never creates a school
    assert "Gymnasium No. 5" not in client.get("/u/pupil").text  # others see only the username


def test_a_listed_school_is_matched_ignoring_case(client, db):
    school = School(name="Лицей Билим")
    db.add(school)
    db.commit()
    assert "Лицей Билим" in client.get("/auth/register").text

    assert register(client, school="лицей  БИЛИМ").status_code == 303

    user = db.scalars(select(User).where(User.username == "pupil")).one()
    assert user.school_id == school.id and user.school_name is None


# --------------------------------------------------------------------------- #
# Migration
# --------------------------------------------------------------------------- #
def test_migration_marks_issues_36_to_39_done(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    _alembic(url, "c1d2e3f4a5b6")
    engine = create_engine(url)
    wording = {
        36: "text boxes are not always in the same format. Some narrow",
        37: "Allow text box and searching for a school. and if no school found",
        38: "let's use scrolling option instead of clicking arrows of choosing a grade",
        39: "when I submit a question for review, I only submit it in the particular language.",
        40: "A different issue that must stay open",
    }
    with engine.begin() as c:
        c.execute(text("DELETE FROM issues"))
        for number, description in wording.items():
            c.execute(text(
                "INSERT INTO issues (id, description, issue_type, status, created_at, updated_at) "
                "VALUES (:i, :d, 'bug', 'submitted', :n, :n)"),
                {"i": number, "d": description, "n": "2026-11-29 00:00:00"})
    _alembic(url, "head")
    with engine.connect() as c:
        status = dict(c.execute(text("SELECT id, status FROM issues WHERE id <= 40")).all())
    assert status == {36: "done", 37: "done", 38: "done", 39: "done", 40: "submitted"}
