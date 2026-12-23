"""The archive holds papers of any olympiad, and drafts never invent an answer."""
from __future__ import annotations

import gzip
import io
import json

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import IntegrityError

from app.archive import sections, transfer
from app.archive.olympiads import ensure_olympiads, get_ibo, slug
from app.models.archive import IboAnswer, IboExam, IboExplanation, IboItem, IboItemOption, IboQuestion, Olympiad
from app.models.content import Question
from app.models.enums import QuestionStatus, QuestionType, Role
from app.services import markup
from app.services.archive_templates import build_draft, source_label
from tests.conftest import make_user, sign_in
from tests.test_archive_papers import _alembic
from tests.test_archive_templates import make_archive_question
from tests.test_archive_transfer import _dump, _empty_engine


def make_paper(db, code="USABO", year=2013, paper="A", number=1, **question) -> IboQuestion:
    ensure_olympiads(db)
    olympiad = db.scalars(select(Olympiad).where(Olympiad.code == code)).one()
    exam = IboExam(olympiad_id=olympiad.id, year=year, paper_code=paper, title="x", language="en", extra={})
    db.add(exam)
    db.flush()
    q = IboQuestion(exam_id=exam.id, number=number, label=f"Q. {number}", format="mixed", status="active",
                    language="en", parse_notes=[], tags=[], extra={}, **question)
    db.add(q)
    db.commit()
    return q


def add_item(db, q, kind, text_, answer=None, status="official", options=(), why=None):
    position = db.query(IboItem).filter_by(question_id=q.id).count()
    item = IboItem(question_id=q.id, position=position, label=str(position + 1), item_type=kind,
                   text=text_, text_plain=text_, lang="en", attrs={})
    db.add(item)
    db.flush()
    for i, option in enumerate(options):
        db.add(IboItemOption(item_id=item.id, position=i, label="ABCDE"[i], text=option, lang="en"))
    if answer is not None:
        db.add(IboAnswer(item_id=item.id, value=answer, value_text=str(next(iter(answer.values()))), status=status))
    if why:
        db.add(IboExplanation(question_id=q.id, item_id=item.id, position=position, text=why, text_plain=why, lang="en"))
    db.commit()
    db.refresh(q)


# --------------------------------------------------------------------------- #
# Several olympiads side by side
# --------------------------------------------------------------------------- #
def test_the_same_year_and_paper_can_exist_in_two_olympiads(db):
    ibo, usabo = make_archive_question(db), make_paper(db)
    assert source_label(ibo) == "IBO 2013 A 1" and source_label(usabo) == "USABO 2013 A Q. 1"
    db.add(IboExam(olympiad_id=get_ibo(db).id, year=2013, paper_code="A", title="x", language="en", extra={}))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_ibo_section_list_does_not_apply_to_others(db):
    ibo, usabo = make_paper(db, "IBO", 2015), make_paper(db, "USABO", 2015)
    named = make_paper(db, "BBO", 2015, section="Ecology")
    sections.assign_section_groups(db)
    assert ibo.section_group == "animal-anatomy-physiology"  # from the data file
    assert usabo.section_group is None
    assert named.section_group == "ecology"  # a clear printed name works for everyone


def test_filtering_by_olympiad(client, db):
    ibo, usabo = make_archive_question(db), make_paper(db, year=2019, paper="Semifinal")
    sign_in(client, make_user(db, "author1", Role.AUTHOR))

    def found(query=""):
        page = client.get(f"/creative/archive{query}").text
        return [q.id for q in (ibo, usabo) if f"/creative/archive/{q.id}/use" in page], page

    ids, page = found()
    assert ids == [ibo.id, usabo.id] and "USABO 2019 Semifinal Q. 1" in page
    ids, page = found("?olympiad=USABO")
    assert ids == [usabo.id] and '<option value="2013"' not in page
    # left over from the IBO filter: ignored rather than an empty list
    assert found("?olympiad=USABO&year=2013&paper=A")[0] == [usabo.id]
    assert found("?olympiad=IBO&paper=1")[0] == [ibo.id]
    assert found("?olympiad=nonsense")[0] == [ibo.id, usabo.id]


def test_a_paper_really_called_1_can_be_filtered(client, db):
    q = make_paper(db, year=2020, paper="1")
    sign_in(client, make_user(db, "author1", Role.AUTHOR))
    assert f"/creative/archive/{q.id}/use" in client.get("/creative/archive?paper=1").text


def test_a_draft_names_its_real_source(db):
    q = make_paper(db, "UofT NBC", 2019)
    draft = build_draft(db, q, make_user(db, "a1", Role.AUTHOR).id)
    assert draft.source_ref == "UofT NBC 2019 A Q. 1"
    assert draft.tags == [f"{slug('UofT NBC')}-archive", "uoft-nbc-2019"]
    assert build_draft(db, make_archive_question(db), draft.author_id).tags == ["ibo-archive", "ibo-2013"]


# --------------------------------------------------------------------------- #
# Managing olympiads
# --------------------------------------------------------------------------- #
def test_reviewers_add_and_edit_olympiads(client, db):
    ensure_olympiads(db)
    db.commit()
    sign_in(client, make_user(db, "auth", Role.AUTHOR))
    assert client.get("/creative/archive/olympiads").status_code == 403
    assert client.post("/creative/archive/olympiads", data={"code": "X", "name": "Y"}).status_code == 403

    sign_in(client, make_user(db, "rev", Role.REVIEWER))
    new = {"code": " ABO ", "name": "Australian  Olympiad", "country": "Australia", "usage_notes": "Open"}
    assert client.post("/creative/archive/olympiads", data=new, follow_redirects=False).status_code == 303
    row = db.scalars(select(Olympiad).where(Olympiad.code == "ABO")).one()
    assert row.name == "Australian Olympiad" and row.usage_notes == "Open"

    url = f"/creative/archive/olympiads/{row.id}"
    client.post(url, data={**new, "country": ""})
    db.refresh(row)
    assert row.country is None
    for bad in ({"code": "usabo", "name": "x"}, {"code": "", "name": "x"}, {"code": "Z", "name": " "}):
        page = client.post(url, data=bad)
        assert page.status_code == 400 and 'role="alert"' in page.text
    assert client.post("/creative/archive/olympiads/999", data=new).status_code == 404

    ibo = get_ibo(db)
    client.post(f"/creative/archive/olympiads/{ibo.id}", data={"code": "Other", "name": "Renamed"})
    db.refresh(ibo)
    assert ibo.code == "IBO" and ibo.name == "Renamed"


@pytest.mark.parametrize("lang", ["en", "ru", "ky"])
def test_pages_are_translated(client, db, lang):
    make_archive_question(db)
    sign_in(client, make_user(db, "rev", Role.REVIEWER))
    for url in ("/creative/archive/olympiads", "/creative/archive"):
        page = client.get(f"{url}?lang={lang}").text
        assert ">olympiads." not in page and ">archive." not in page


# --------------------------------------------------------------------------- #
# Answers
# --------------------------------------------------------------------------- #
@pytest.fixture()
def unanswered(client, db):
    """A signed-in author's draft: A is true, B has no answer, C only a suggestion."""
    make_archive_question(db)  # brings the topics
    q = make_paper(db, year=2019, section="Ecology")
    add_item(db, q, "true_false", "First", {"bool": True})
    add_item(db, q, "true_false", "Second")
    add_item(db, q, "true_false", "Third", {"bool": True}, status="suggested")
    author = make_user(db, "author1", Role.AUTHOR)
    draft = build_draft(db, q, author.id)
    draft.tr("en").stem = "Stem"
    db.commit()
    db.refresh(draft)
    sign_in(client, author)
    return draft


def save(client, draft, truths, **extra):
    data = {"stem__en": "Stem", "question_type": "tf_block", "topic_id": draft.topic_id, **extra}
    for s, truth in zip(draft.statements, truths):
        data[f"st__{s.id}__text__en"] = s.text("en")
        if truth:
            data[f"st__{s.id}__true"] = truth
    return client.post(f"/creative/questions/{draft.id}", data=data, follow_redirects=False)


def test_missing_answers_are_flagged_and_block_review(client, db, unanswered):
    assert [s.needs_answer for s in unanswered.statements] == [False, True, True]
    page = client.get(f"/creative/questions/{unanswered.id}?lang=en").text
    b = unanswered.statements[1].id
    assert f'id="st__{b}__true_on"' in page and "Answer missing" in page

    # Saving without choosing changes nothing about B; choosing False settles C.
    assert save(client, unanswered, ["on", None, "off"]).status_code == 303
    db.refresh(unanswered)
    assert [(s.is_true, s.needs_answer) for s in unanswered.statements] == [(True, False), (False, True), (False, False)]
    sent = client.post(f"/creative/questions/{unanswered.id}/submit", data={"languages": ["en"]}, follow_redirects=False)
    assert sent.status_code == 400 and "Statement B has no answer" in sent.text
    assert unanswered.status is QuestionStatus.DRAFT

    save(client, unanswered, ["on", "on", None])
    sent = client.post(f"/creative/questions/{unanswered.id}/submit", data={"languages": ["en"]}, follow_redirects=False)
    assert sent.status_code == 303
    assert [s.is_true for s in unanswered.statements] == [True, True, False]


def test_a_copy_keeps_the_flag(client, db, unanswered):
    client.post(f"/creative/questions/{unanswered.id}/clone", follow_redirects=False)
    copy = db.query(Question).filter_by(template_of_id=unanswered.id).one()
    assert [s.needs_answer for s in copy.statements] == [False, True, True]


def test_every_choice_part_is_kept_and_no_answer_shows_in_the_text(db):
    q = make_paper(db)
    add_item(db, q, "single_choice", "Pick one", {"option": "B"}, options=["H<sub>2</sub>O", "ATP"], why="Because first")
    add_item(db, q, "single_choice", "Then pick", {"option": "A"}, options=["Root", "Leaf"], why="Because second")
    add_item(db, q, "numeric", "How many?", {"number": 131})
    draft = build_draft(db, q, make_user(db, "a1", Role.AUTHOR).id)
    db.commit()
    db.refresh(draft)
    en = draft.tr("en")
    assert draft.question_type is QuestionType.MCQ_SINGLE
    assert [(s.text("en"), s.is_true) for s in draft.statements] == [("H~2~O", False), ("ATP", True)]
    assert "**2.** Then pick\nA) Root\nB) Leaf" in en.stem and "**3.** How many?" in en.stem
    assert "131" not in en.stem and "answer" not in en.stem.lower()
    assert "**2.** A **3.** 131" in en.general_explanation
    assert "Because first" in en.general_explanation and "Because second" in en.general_explanation
    assert "<br" in str(markup.render(en.stem))  # options on separate lines


# --------------------------------------------------------------------------- #
# Moving data
# --------------------------------------------------------------------------- #
def test_transfer_keeps_olympiads_and_reads_old_dumps(db, tmp_path):
    make_archive_question(db)
    make_paper(db)
    lines = gzip.decompress(_dump(db)).splitlines()
    target = _empty_engine(tmp_path)
    codes = select(Olympiad.code, IboExam.year).join(IboExam).order_by(Olympiad.code)
    with target.begin() as conn:
        transfer.load(conn, io.BytesIO(_dump(db)))
        assert conn.execute(codes).all() == [("IBO", 2013), ("USABO", 2013)]

    # What a dump looked like before olympiads: no table, no column, IBO only.
    old, usabo = [], next(e.id for e in db.scalars(select(IboExam)) if e.olympiad.code == "USABO")
    for line in map(json.loads, lines):
        if "tables" in line:
            line["tables"].remove("ibo_olympiads")
        elif line["t"] == "ibo_olympiads" or usabo in (line["r"].get("exam_id"), line["r"]["id"] if line["t"] == "ibo_exams" else None):
            continue
        else:
            line["r"].pop("olympiad_id", None)
        old.append(json.dumps(line))
    with target.begin() as conn:
        transfer.load(conn, io.BytesIO(gzip.compress("\n".join(old).encode())))
        assert conn.execute(codes).all() == [("IBO", 2013)]


def test_migration_files_existing_papers_under_ibo(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    _alembic(url, "e9f0a1b2c3d4")
    engine, now = create_engine(url), "2026-12-23 00:00:00"
    with engine.begin() as c:
        c.execute(text("INSERT INTO ibo_exams (id, year, paper_code, title, language, extra, created_at, updated_at) "
                       "VALUES (7, 2017, 'A', 't', 'en', '{}', :n, :n)"), {"n": now})
        c.execute(text("INSERT INTO ibo_questions (id, exam_id, number, label, format, status, language, needs_review, "
                       "parse_notes, tags, extra, created_at, updated_at) "
                       "VALUES (9, 7, 1, '1', 'true_false', 'active', 'en', 0, '[]', '[]', '{}', :n, :n)"), {"n": now})
        c.execute(text("DELETE FROM issues"))
        c.execute(text("INSERT INTO issues (id, description, issue_type, status, created_at, updated_at) VALUES "
                       "(48, 'In creative mode, I would like to have a reviewing and canonicalization of imported', "
                       "'feature', 'submitted', :n, :n)"), {"n": now})
    _alembic(url, "f0a1b2c3d4e5")
    with engine.connect() as c:
        assert c.execute(text("SELECT e.id, o.code FROM ibo_exams e JOIN ibo_olympiads o ON o.id = e.olympiad_id")).all() == [(7, "IBO")]
        assert c.execute(text("SELECT exam_id FROM ibo_questions")).all() == [(7,)]
        assert c.execute(text("SELECT status FROM issues WHERE id = 48")).scalar() == "working_on"
