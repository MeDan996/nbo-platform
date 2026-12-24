"""Importing question banks (issues 46 and 48). A stand-in replaces the model."""
from __future__ import annotations

import html
import io
import json
import re
from datetime import timedelta

import pymupdf
import pytest
from sqlalchemy import create_engine, inspect, select, text

from app.archive.olympiads import ensure_olympiads
from app.config import settings
from app.db import utcnow
from app.models.archive import IboAnswer, IboExam, IboQuestion, Olympiad
from app.models.enums import ImportQuestionStatus, ImportStatus, QuestionType, Role, TaskStatus
from app.models.imports import ImportJob, ImportQuestion, ImportTask
from app.services import llm
from app.services.archive_templates import build_draft
from app.services.imports import assemble, extract, readers, worker
from tests.conftest import make_user, sign_in
from tests.test_archive_papers import _alembic

YELLOW = (1, 1, 0)


@pytest.fixture(autouse=True)
def fake_settings(monkeypatch):
    monkeypatch.setattr(settings, "azure_openai_endpoint", "https://example.invalid/openai/v1")
    monkeypatch.setattr(settings, "azure_openai_deployment", "test")
    monkeypatch.setattr(settings, "azure_openai_api_key", "test-key")


def make_pdf(*pages) -> bytes:
    """Each page is a list of lines; ("text", True) is highlighted, a colour is a square."""
    doc = pymupdf.open()
    for lines in pages:
        page = doc.new_page()
        y = 80
        for line in lines:
            if isinstance(line, tuple) and isinstance(line[1], bool):
                page.draw_rect(pymupdf.Rect(70, y - 11, 300, y + 4), fill=YELLOW, color=None)
                line = line[0]
            if isinstance(line, tuple):  # a picture
                pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 40, 40), False)
                pix.set_rect(pix.irect, line)
                page.insert_image(pymupdf.Rect(100, y, 200, y + 100), pixmap=pix)
                y += 120
                continue
            page.insert_text((72, y), line)
            y += 20
    return doc.tobytes()


NO_SOURCE = {"printed": "", "olympiad": "", "year": 0, "paper": "", "number": ""}


def question(number, page=1, part="", last=None, answer="", stem=None, options="ABC", **extra):
    return {
        "part": part, "number": str(number), "page": page, "language": "en", "source": NO_SOURCE, "last_page": last or page,
        "stem": stem or [block(f"Question {number}?")],
        "items": [{"label": "", "type": "single_choice", "text": "", "answer": answer, "explanation": "",
                   "options": [{"label": f"{o.lower()}.", "text": f"Option {o}"} for o in options]}],
        "explanation": "", "section": "ecology", "points": 0, **extra,
    }


def block(text="", kind="text", page=0, box=(0, 0, 0, 0), rows=(), picture=0):
    return {"kind": kind, "text": text, "rows": [list(r) for r in rows], "page": page, "picture": picture,
            "box": dict(zip(("left", "top", "right", "bottom"), box))}


def entry(number, answer, part="", item="", explanation="", source=""):
    return {"part": part, "number": str(number), "source": source, "item": item, "answer": answer, "explanation": explanation}


PLAN = {"files": [{"file": 1, "role": "questions", "language": "en", "summary": "The exam", "answers_from": 0},
                  {"file": 2, "role": "answer_key", "language": "en", "summary": "The key", "answers_from": 0}],
        "olympiad": "USABO", "olympiad_name": "USABO", "year": 2018, "paper": "Semifinal", "parts": [], "is_collection": False, "sources": [],
        "expected_questions": 3, "answers": "A separate key", "remarks": ""}


class Model:
    """Answers by the kind of request; replies are values, functions or errors."""

    def __init__(self, monkeypatch):
        self.replies = {"plan": PLAN, "questions": {"questions": []}, "answers": {"answers": []}, "suggest": {"answers": []}}
        self.asked = []
        monkeypatch.setattr(llm, "ask_json", self.ask)

    def ask(self, task, system, user, schema, images=None, timeout=None):
        kind = task.removeprefix("import_")
        self.asked.append((kind, system, user, images or []))
        reply = self.replies[kind]
        if callable(reply):
            reply = reply(system, user)
        if isinstance(reply, Exception):
            raise reply
        return json.loads(json.dumps(reply))


@pytest.fixture()
def model(monkeypatch):
    return Model(monkeypatch)


@pytest.fixture()
def people(db):
    ensure_olympiads(db)
    db.commit()
    return {name: make_user(db, name, role) for name, role in
            [("author", Role.AUTHOR), ("other", Role.AUTHOR), ("rev", Role.REVIEWER), ("boss", Role.ADMIN)]}


@pytest.fixture()
def work(SessionFactory, db):
    def _work(limit=50):
        for _ in range(limit):
            if not worker.run_one(SessionFactory):
                break
        else:
            raise AssertionError("the worker does not finish")
        db.expire_all()
    return _work


EXAM = make_pdf(["1. Question 1?", "2. Question 2?"], ["3. Question 3?"])
KEY = make_pdf(["1 A", "2 B", "3 C"])


def upload(client, *files, notes=""):
    files = files or (("exam.pdf", EXAM), ("key.pdf", KEY))
    return client.post("/creative/imports", files=[("files", f) for f in files], data={"notes": notes}, follow_redirects=False)


def confirm(client, db, job, **changes):
    olympiad = db.scalars(select(Olympiad).where(Olympiad.code == "USABO")).one()
    data = {"olympiad_id": olympiad.id, "year": 2018, "paper_code": "Semifinal", "language": "en",
            "expected_questions": 3, **{f"role__{f.id}": r for f, r in zip(job.files, ("questions", "answer_key"))}, **changes}
    return client.post(f"/creative/imports/{job.id}/plan", data=data, follow_redirects=False)


@pytest.fixture()
def ready(client, db, model, people, work):
    """A job read to the end: 1 and 2 answered by the key, 3 only by a suggestion."""
    model.replies["questions"] = {"questions": [question(1), question(2, answer="A"), question(3, page=2)]}
    model.replies["answers"] = {"answers": [entry(1, "A"), entry(2, "b", explanation="Because")]}
    model.replies["suggest"] = lambda system, user: {"answers": [
        {"question": q["id"], "item": 0, "answer": "C", "reason": "Likely"} for q in json.loads(user)]}
    sign_in(client, people["author"])
    assert upload(client).status_code == 303
    work()
    job = db.scalars(select(ImportJob)).one()
    assert confirm(client, db, job).status_code == 303
    work()
    return job


# --------------------------------------------------------------------------- #
# Reading files
# --------------------------------------------------------------------------- #
def test_highlighted_words_are_marked():
    page = readers.pages_of(make_pdf(["A. Red", ("B. Green", True), "C. Blue"]), 1, 1)[0]
    assert page.text == "A. Red\n[[B. Green]]\nC. Blue"
    assert page.image.startswith(b"\x89PNG")


def test_a_figure_is_taken_whole_and_without_highlighting():
    data = make_pdf([(200, 30, 30), ("(a) this one", True)])
    # The box misses the edges of the picture, which is at 100-200 x 80-180 points.
    box = readers.snap_box(data, 1, [180, 110, 320, 240])
    w, h = 595 / 1000, 842 / 1000
    assert box[0] * w == pytest.approx(100, abs=1) and box[3] * h >= 201.9
    png, _, _ = readers.crop_figure(data, 1, [100, 80, 600, 300])
    pix = pymupdf.Pixmap(png)
    colours = {pix.pixel(x, y) for x in range(0, pix.width, 3) for y in range(0, pix.height, 3)}
    assert (200, 30, 30) in colours and (255, 255, 0) not in colours


@pytest.mark.parametrize("kind, data", [
    ("csv", "№;Вопрос;Ответ\n1;Что?;A\n2;Где?;B\n".encode("cp1251")),
    ("csv", "№,Вопрос,Ответ\n1,Что?,A\n2,Где?,B\n".encode("utf-8-sig")),
    ("json", json.dumps({"title": "№ Вопрос", "questions": [{"q": "Что?"}, {"q": "Где?"}]}).encode()),
])
def test_tables_and_json_are_read(kind, data):
    pages = readers.blocks_of(readers.read_blocks(kind, data).blocks, 1, 9)
    assert len(pages) == 1 and pages[0].image is None
    assert all(word in pages[0].text for word in ("Вопрос", "Что?", "Где?"))


def test_a_long_workbook_is_cut_into_blocks_that_keep_the_headings():
    from openpyxl import Workbook

    book = Workbook()
    book.active.append(["Question", "Answer"])
    for n in range(300):
        book.active.append([f"Question number {n} " + "x" * 60, "A"])
    out = io.BytesIO()
    book.save(out)
    pages = readers.blocks_of(readers.read_blocks("xlsx", out.getvalue()).blocks, 1, 99)
    assert len(pages) > 2
    assert all('First row: ["Question", "Answer"]' in p.text for p in pages)
    assert sum(p.text.count("Question number") for p in pages) == 300


def test_unusable_files_are_refused_with_a_reason(client, db, model, people):
    locked = pymupdf.open(stream=EXAM).tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="y")
    sign_in(client, people["author"])
    for name, data, words in [("a.doc", b"x", "Save old Word"), ("a.docx", b"PK", "damaged"), ("a.jpg", b"no", "damaged"), ("a.zip", b"PK", "damaged"), ("a.pdf", b"not a pdf", "damaged"),
                              ("a.xlsx", b"nonsense", "damaged"), ("a.csv", b"", "empty"), ("a.pdf", locked, "password")]:
        response = client.post("/creative/imports?lang=en", files=[("files", (name, data))])
        assert response.status_code == 400 and words in response.text, name
    assert db.query(ImportJob).count() == 0


# --------------------------------------------------------------------------- #
# Answers and checks
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("kind, raw, value", [
    ("single_choice", "c", {"option": "C"}), ("single_choice", "(B)", {"option": "B"}),
    ("single_choice", "C) CD8 T cells", {"option": "C"}), ("single_choice", "Option A", {"option": "A"}),
    ("single_choice", "F", None), ("single_choice", "A, B", None), ("single_choice", "", None),
    ("multiple_choice", "A, C", {"options": ["A", "C"]}), ("multiple_choice", "ac", {"options": ["A", "C"]}),
    ("true_false", "True", {"bool": True}), ("true_false", "неверно", {"bool": False}), ("true_false", "maybe", None),
    ("numeric", "1 200,5 mm", {"number": 1200.5, "unit": "mm"}), ("numeric", "−0.12", {"number": -0.12}),
    ("text", "xylem", {"text": "xylem"}),
])
def test_answers_are_understood(kind, raw, value):
    options = [{"label": o, "text": f"Option {o}"} for o in "ABC"]
    assert assemble.answer_value({"type": kind, "options": options, "answer": raw}) == value


def test_text_keeps_only_the_allowed_tags():
    assert assemble.to_rich("p < 0.05 & <i>E. coli</i>\n<script>x</script>") == (
        "p &lt; 0.05 &amp; <i>E. coli</i><br>&lt;script&gt;x&lt;/script&gt;")
    assert assemble.to_rich("H<sub>2O") == "H2O"
    assert assemble.tidy("[[B. Green]]") == "B. Green"


def test_parts_that_restart_the_numbering_are_kept_apart():
    batches = [(1, 1, 4, {"questions": [question(1, part="A"), question(2, part="A"), question(1, page=3, part="Part C"),
                                        question(9, page=5)]}),  # starts on the page shown only for context
               (1, 5, 8, {"questions": [question(9, page=5, part="A")]})]
    found = [q for _, q in assemble.put_together(batches, [entry(1, "A", part="A"), entry(1, "B", part="C"), entry(2, "C")])]
    assert [q["label"] for q in found] == ["A 1", "2", "Part C 1", "9"]
    assert [q["items"][0]["answer"] for q in found] == ["A", "C", "B", ""]
    assert not any(q["repeated"] for q in found)
    assert assemble.missing_numbers(found) == ["A 3", "A 4", "A 5", "A 6", "A 7", "A 8"]


def test_problems_are_noticed():
    def codes(**changes):
        return {w["code"] for w in assemble.check({**assemble.question_from_reply(question(1, answer="A")), **changes})}

    assert codes() == set()
    assert codes(stem=[{"kind": "text", "text": "In the figure below, what is X?"}]) == {"no_figure"}
    assert codes(stem=[]) == {"no_text"} and codes(items=[]) == {"no_items"} and codes(number="") == {"no_number"}
    few = assemble.question_from_reply(question(1, options="A"))
    assert {w["code"] for w in assemble.check(few)} == {"few_options", "no_answer"}


# --------------------------------------------------------------------------- #
# The whole way
# --------------------------------------------------------------------------- #
def test_from_files_to_questions_ready_for_review(client, db, model, ready):
    assert ready.status is ImportStatus.READY
    assert [k for k, *_ in model.asked] == ["plan", "questions", "answers", "suggest"]
    one, two, three = ready.questions
    assert [(q.data["items"][0]["answer"], q.data["items"][0]["source"]) for q in ready.questions] == [
        ("A", "key"), ("b", "key"), ("C", "suggested")]
    assert one.warnings == [] and three.warnings == [{"code": "suggested", "item": ""}]
    # The paper marked A, the key says B: the key is used and the reviewer is told.
    assert two.warnings == [{"code": "key_differs", "item": "", "answer": "A"}]
    assert two.data["items"][0]["explanation"] == "Because"
    page = client.get(f"/creative/imports/{ready.id}?lang=en").text
    assert "3 questions found" in page and "Send for review" in page and "The key and the paper disagree" in page


def test_pages_are_sent_as_text_and_pictures_with_one_page_ahead(client, db, model, people, work):
    sign_in(client, people["author"])
    upload(client, ("long.pdf", make_pdf(*[[f"{n}. Page {n}"] for n in range(1, 7)])), notes="Look at the colours")
    work()
    job = db.scalars(select(ImportJob)).one()
    confirm(client, db, job, notes="Look at the colours")
    work()
    first, second = [a for a in model.asked if a[0] == "questions"]
    assert [c for c, _ in first[3]] == ["Page 1:", "Page 2:", "Page 3:", "Page 4:", "Page 5:"]
    assert "pages 1 to 4" in first[1] and "do not return questions that start on it" in first[1]
    assert [c for c, _ in second[3]] == ["Page 5:", "Page 6:"]
    assert "Look at the colours" in first[2] and "6. Page 6" in second[2]


def test_the_plan_has_to_be_complete_and_new(client, db, model, people, work):
    sign_in(client, people["author"])
    upload(client)
    work()
    job = db.scalars(select(ImportJob)).one()
    page = client.get(f"/creative/imports/{job.id}?lang=en").text
    assert 'value="Semifinal"' in page and re.search(r'value="answer_key" selected', page)
    usabo = db.scalars(select(Olympiad).where(Olympiad.code == "USABO")).one()
    for changes, words in [({"olympiad_id": ""}, "Fill in"), ({"year": "18"}, "Check the year"),
                           ({f"role__{job.files[0].id}": "ignore"}, "must have questions")]:
        response = confirm(client, db, job, **changes)
        assert response.status_code == 400 and 'role="alert"' in response.text, words
    exam = IboExam(olympiad_id=usabo.id, year=2018, paper_code="Semifinal", title="x", language="en", extra={})
    db.add(exam)
    db.flush()
    db.add(IboQuestion(exam_id=exam.id, number=1, label="1", language="en", parse_notes=[], tags=[], extra={}))
    db.commit()
    assert confirm(client, db, job).status_code == 400
    assert confirm(client, db, job, paper_code="Open").status_code == 303
    assert confirm(client, db, job, paper_code="Open").status_code == 409  # a second click


def form_of(page: str) -> dict:
    """The edit form as a browser would send it."""
    form = page[page.index('<form method="post" action="/creative/imports/'):]
    data = {}
    for tag in re.findall(r"<input[^>]*>", form):
        name, value = re.search(r'name="([^"]+)"', tag), re.search(r'value="([^"]*)"', tag)
        if name and "checkbox" not in tag:
            data[name[1]] = value[1] if value else ""
    for name, value in re.findall(r'<textarea[^>]*name="([^"]+)"[^>]*>(.*?)</textarea>', form, re.S):
        data[name] = value
    for name, body in re.findall(r'<select[^>]*name="([^"]+)"[^>]*>(.*?)</select>', form, re.S):
        chosen = re.search(r'value="([^"]*)" selected', body)
        data[name] = chosen[1] if chosen else ""
    return {name: html.unescape(value) for name, value in data.items()}


def decide(client, row, action, **changes):
    url = f"/creative/imports/{row.job_id}/questions/{row.id}"
    data = {**form_of(client.get(url).text), **changes, "action": action}
    return client.post(url, data=data, follow_redirects=False)


def test_review_and_use_as_a_template(client, db, people, ready):
    client.post(f"/creative/imports/{ready.id}/send", follow_redirects=False)
    sign_in(client, people["rev"])
    one, two, three = ready.questions
    # Correct a text while approving; the browser goes on to the next question.
    response = decide(client, one, "approve", stem__0="What is <i>E. coli</i> & CO<sub>2</sub>?")
    assert response.headers["location"].endswith(f"/questions/{two.id}")
    decide(client, two, "reject")
    # The suggestion was not confirmed, so the archive has no official answer.
    assert decide(client, three, "approve").headers["location"] == f"/creative/imports/{ready.id}"
    db.expire_all()
    assert ready.status is ImportStatus.DONE
    assert [q.status for q in ready.questions] == [
        ImportQuestionStatus.APPROVED, ImportQuestionStatus.REJECTED, ImportQuestionStatus.APPROVED]

    exam = db.scalars(select(IboExam)).one()
    assert (exam.olympiad.code, exam.year, exam.paper_code) == ("USABO", 2018, "Semifinal")
    assert [(q.number, q.label, q.section_group, q.needs_review) for q in exam.questions] == [
        (1, "Q. 1", "ecology", False), (3, "Q. 3", "ecology", True)]
    assert [a.status for a in db.scalars(select(IboAnswer).order_by(IboAnswer.id))] == ["official", "suggested"]

    draft = build_draft(db, exam.questions[0], people["rev"].id)
    db.commit()
    db.refresh(draft)
    assert draft.source_ref == "USABO 2018 Semifinal Q. 1" and draft.question_type is QuestionType.MCQ_SINGLE
    assert draft.tr("en").stem == "What is *E. coli* & CO~2~?"
    assert [s.is_true for s in draft.statements] == [True, False, False]
    unanswered = build_draft(db, exam.questions[1], people["rev"].id)
    db.commit()
    db.refresh(unanswered)
    assert not any(s.is_true for s in unanswered.statements)
    for q in exam.questions:
        assert client.get(f"/creative/archive/{q.id}").status_code == 200


def test_a_confirmed_suggestion_becomes_official(client, db, people, ready):
    client.post(f"/creative/imports/{ready.id}/send")
    sign_in(client, people["rev"])
    decide(client, ready.questions[2], "approve", item__0__confirm="1")
    answer = db.scalars(select(IboAnswer)).one()
    assert (answer.status, answer.value) == ("official", {"option": "C"})


def test_a_typed_answer_replaces_the_suggestion(client, db, ready):
    row = ready.questions[2]
    assert decide(client, row, "save", item__0__answer="b").status_code == 303
    db.refresh(row)
    assert (row.data["items"][0]["answer"], row.data["items"][0]["source"]) == ("b", "person") and row.warnings == []


def test_figures_can_be_redrawn_and_added(client, db, ready):
    row = ready.questions[0]
    decide(client, row, "save", stem__new__box="1,100,100,500,400")
    db.refresh(row)
    assert row.data["stem"][1] == {"kind": "figure", "page": 1, "box": [100, 100, 500, 400]}
    decide(client, row, "save", stem__1__box="2,0,0,300,300")
    db.refresh(row)
    assert (row.data["stem"][1]["page"], row.data["stem"][1]["box"]) == (2, [0, 0, 300, 300])
    for bad in ("9,0,0,300,300", "1,300,0,100,300", "1,0,0,2000,300", "x"):
        decide(client, row, "save", stem__1__box=bad)
        db.refresh(row)
        assert row.data["stem"][1]["page"] == 2


def test_the_uploader_cannot_confirm_a_suggestion(client, db, ready):
    decide(client, ready.questions[2], "save", item__0__confirm="1")
    db.expire_all()
    assert ready.questions[2].data["items"][0]["source"] == "suggested"


def test_who_may_do_what(client, db, people, ready):
    url, row = f"/creative/imports/{ready.id}", ready.questions[0]
    sign_in(client, people["other"])
    assert client.get(url).status_code == 403
    assert client.get(f"{url}/files/{ready.files[0].id}/pages/1.png").status_code == 403
    assert "USABO 2018" not in client.get("/creative/imports").text
    sign_in(client, people["rev"])
    assert client.get(url).status_code == 200
    assert client.post(f"{url}/send").status_code == 403  # not theirs, and not sent yet
    assert client.post(f"{url}/questions/{row.id}", data={"action": "approve"}).status_code == 403
    sign_in(client, people["author"])
    client.post(f"{url}/send")
    # Sent: the uploader can neither change nor approve it any more.
    assert client.post(f"{url}/questions/{row.id}", data={"action": "save"}).status_code == 403
    assert client.post(f"{url}/questions/{row.id}", data={"action": "approve"}).status_code == 403
    assert db.query(IboQuestion).count() == 0


@pytest.mark.parametrize("who, allowed", [("rev", False), ("boss", True)])
def test_only_admins_approve_their_own_uploads(client, db, people, ready, who, allowed):
    ready.uploader_id = people[who].id
    ready.status = ImportStatus.IN_REVIEW
    db.commit()
    sign_in(client, people[who])
    response = client.post(f"/creative/imports/{ready.id}/questions/{ready.questions[1].id}",
                           data={"action": "reject"}, follow_redirects=False)
    assert response.status_code == (303 if allowed else 403)


def test_a_broken_question_cannot_be_approved(client, db, people, ready):
    client.post(f"/creative/imports/{ready.id}/send")
    sign_in(client, people["rev"])
    response = decide(client, ready.questions[0], "approve", item__0__answer="Z")
    assert response.headers["location"].endswith("?blocked=1")
    db.expire_all()
    assert ready.questions[0].status is ImportQuestionStatus.WAITING and db.query(IboQuestion).count() == 0


def test_a_rejected_question_can_be_reconsidered(client, db, people, ready):
    client.post(f"/creative/imports/{ready.id}/send")
    sign_in(client, people["rev"])
    for row in ready.questions:
        decide(client, row, "reject")
    db.expire_all()
    assert ready.status is ImportStatus.DONE
    client.post(f"/creative/imports/{ready.id}/questions/{ready.questions[0].id}", data={"action": "reopen"})
    db.expire_all()
    assert ready.status is ImportStatus.IN_REVIEW and ready.questions[0].status is ImportQuestionStatus.WAITING


def test_a_question_with_everything(client, db, model, people, work):
    """A figure, a table, several items, several right options, and a second part."""
    data = make_pdf(["1. Look at the figure", (200, 30, 30), ("(a) this one", True)])
    rich = question(1, part="A", stem=[
        block("Look at the figure"), block(kind="figure", page=1, box=(180, 110, 320, 240)),
        block(kind="table", rows=[["Site", "CO<sub>2</sub>"], ["1", "10"]])])
    rich["items"] = [
        {"label": "a", "type": "multiple_choice", "text": "Pick two", "answer": "A,B", "explanation": "",
         "options": [{"label": o, "text": o * 3} for o in "ABC"]},
        {"label": "b", "type": "numeric", "text": "How many?", "answer": "131 bpm", "explanation": "Count", "options": []}]
    model.replies["questions"] = {"questions": [rich, question(1, part="C", answer="A")]}
    sign_in(client, people["boss"])
    upload(client, ("one.pdf", data))
    work()
    job = db.scalars(select(ImportJob)).one()
    confirm(client, db, job)
    work()
    assert job.status is ImportStatus.READY
    client.post(f"/creative/imports/{job.id}/send")
    base = f"/creative/imports/{job.id}"
    assert client.get(f"{base}/questions/{job.questions[0].id}/figures/1.png").content.startswith(b"\x89PNG")
    assert client.get(f"{base}/files/{job.files[0].id}/pages/1.png").content.startswith(b"\x89PNG")
    # Approved out of order: the first question printed as 1 still gets that number.
    for row in reversed(job.questions):
        decide(client, row, "approve")
    first, second = db.scalars(select(IboQuestion).order_by(IboQuestion.number))
    assert (first.number, first.label, second.label) == (1, "Q. A 1", "Q. C 1")
    assert [e.role for e in first.elements] == ["paragraph", "figure", "table"]
    assert first.elements[1].asset.data.startswith(b"\x89PNG")
    draft = build_draft(db, first, people["boss"].id)
    db.commit()
    db.refresh(draft)
    assert draft.question_type is QuestionType.MCQ_MULTI and [s.is_true for s in draft.statements] == [True, True, False]
    assert "| Site | CO~2~ |" in draft.tr("en").stem and len(draft.figures) == 1
    assert "131" in draft.tr("en").general_explanation


# --------------------------------------------------------------------------- #
# When something goes wrong
# --------------------------------------------------------------------------- #
def pending(db):
    return db.scalars(select(ImportTask).where(ImportTask.status == TaskStatus.WAITING)).one()


def test_a_busy_service_is_asked_again_later(client, db, model, people, work):
    model.replies["plan"] = llm.LLMError("busy")
    sign_in(client, people["author"])
    upload(client)
    work()
    task = pending(db)
    assert task.lease_until > utcnow() and task.error == "busy"
    assert "being tried again" in client.get(f"/creative/imports/{task.job_id}?lang=en").text
    model.replies["plan"] = PLAN
    task.lease_until = utcnow() - timedelta(seconds=1)
    db.commit()
    work()
    assert db.scalars(select(ImportJob)).one().status is ImportStatus.PLANNED


def test_a_failed_plan_can_be_tried_again(client, db, model, people, work):
    model.replies["plan"] = llm.LLMError("key")
    sign_in(client, people["author"])
    upload(client)
    work()
    job = db.scalars(select(ImportJob)).one()
    assert job.status is ImportStatus.PLAN_FAILED
    assert "rejected the site" in client.get(f"/creative/imports/{job.id}?lang=en").text
    model.replies["plan"] = PLAN
    client.post(f"/creative/imports/{job.id}/retry")
    work()
    assert job.status is ImportStatus.PLANNED


def test_pages_are_halved_until_only_the_refused_one_is_lost(client, db, model, people, work):
    def reply(system, user):
        first, last = map(int, re.search(r"pages (\d+) to (\d+)", system).groups())
        return llm.LLMError("refused") if first <= 3 <= last else {
            "questions": [question(n, page=n, answer="A") for n in range(first, last + 1)]}

    model.replies["questions"] = reply
    sign_in(client, people["author"])
    upload(client, ("long.pdf", make_pdf(*[[f"{n}."] for n in range(1, 7)])))
    work()
    job = db.scalars(select(ImportJob)).one()
    confirm(client, db, job)
    work()
    assert job.status is ImportStatus.INCOMPLETE and job.questions == []
    assert "3–3" in client.get(f"/creative/imports/{job.id}").text
    client.post(f"/creative/imports/{job.id}/continue")
    db.expire_all()
    assert job.status is ImportStatus.READY
    assert [q.data["number"] for q in job.questions] == ["1", "2", "4", "5", "6"]
    assert "Missing numbers: 3" in client.get(f"/creative/imports/{job.id}?lang=en").text


def test_work_cut_short_is_done_again_and_a_late_result_is_ignored(client, db, model, people, SessionFactory, work):
    sign_in(client, people["author"])
    upload(client)
    with SessionFactory() as other:
        assert worker._take(other) is not None  # taken by a process that then dies
    assert worker.run_one(SessionFactory) is False
    task = db.scalars(select(ImportTask)).one()
    db.refresh(task)
    task.lease_until = utcnow() - timedelta(seconds=1)
    db.commit()

    def slow(system, user):  # while the model works, someone else takes the task over
        with SessionFactory() as other:
            row = other.scalars(select(ImportTask)).one()
            row.lease_until = utcnow() + timedelta(minutes=5)
            other.commit()
        return PLAN

    model.replies["plan"] = slow
    assert worker.run_one(SessionFactory) is True
    db.expire_all()
    assert task.status is TaskStatus.RUNNING and task.result is None


def test_deleting(client, db, people, ready):
    url = f"/creative/imports/{ready.id}/delete"
    sign_in(client, people["rev"])
    assert client.post(url).status_code == 403
    sign_in(client, people["author"])
    assert client.post(url, follow_redirects=False).status_code == 303
    assert db.query(ImportJob).count() == db.query(ImportQuestion).count() == db.query(ImportTask).count() == 0


def test_nothing_can_be_uploaded_without_the_ai_service(client, db, people, monkeypatch):
    monkeypatch.setattr(settings, "azure_openai_api_key", "")
    sign_in(client, people["author"])
    assert "not set up" in client.get("/creative/imports?lang=en").text
    assert upload(client).status_code == 400


@pytest.mark.parametrize("lang", ["en", "ru", "ky"])
def test_pages_are_translated(client, db, people, ready, lang):
    for url in ("/creative/imports", f"/creative/imports/{ready.id}",
                f"/creative/imports/{ready.id}/questions/{ready.questions[2].id}"):
        page = client.get(f"{url}?lang={lang}")
        assert page.status_code == 200 and not re.search(r"\bimport\.[a-z_]+", page.text), url


def test_students_have_no_access(client, db):
    sign_in(client, make_user(db))
    assert client.get("/creative/imports").status_code == 403
    assert upload(client).status_code == 403


def test_schemas_are_strict():
    """The service refuses a schema whose objects do not list every property."""
    def walk(node):
        if node.get("type") == "object":
            assert node["additionalProperties"] is False and node["required"] == list(node["properties"])
            for child in node["properties"].values():
                walk(child)
        elif node.get("type") == "array":
            walk(node["items"])

    for schema in (extract.PLAN_SCHEMA, extract.QUESTIONS_SCHEMA, extract.ANSWERS_SCHEMA, extract.SUGGEST_SCHEMA):
        walk(schema)


def test_migration_matches_the_models(tmp_path):
    url = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    _alembic(url, "head")
    engine = create_engine(url)
    for table in (ImportJob, ImportTask, ImportQuestion):
        columns = {c["name"] for c in inspect(engine).get_columns(table.__tablename__)}
        assert columns == set(table.__table__.columns.keys())
    with engine.connect() as c:
        assert c.execute(text("SELECT status FROM issues WHERE description LIKE 'Creative mode can import%'")).scalar() == "done"


def test_a_stage_does_not_end_while_its_tasks_wait(db, people):
    """As when another thread has just begun it."""
    job = ImportJob(title="x", status=ImportStatus.SUGGESTING, uploader_id=people["author"].id,
                    tasks=[ImportTask(kind="questions", status=TaskStatus.DONE), ImportTask(kind="suggest")])
    db.add(job)
    db.commit()
    worker.advance(db, job.id)
    assert job.status is ImportStatus.SUGGESTING


# --------------------------------------------------------------------------- #
# Approving many at once
# --------------------------------------------------------------------------- #
def tick(client, job, rows, extra=(), **headers):
    return client.post(f"/creative/imports/{job.id}/decide", data={"question": [r.id for r in rows], **dict(extra)},
                       headers=headers, follow_redirects=False)


def test_ticked_questions_are_approved_together(client, db, people, ready):
    client.post(f"/creative/imports/{ready.id}/send")
    sign_in(client, people["rev"])
    page = client.get(f"/creative/imports/{ready.id}?lang=en").text
    assert page.count('name="question"') == 3 and "data-tick-all" in page and "import-select.js" in page

    one, two, three = ready.questions
    response = tick(client, ready, [one, two])
    assert response.headers["location"].endswith("?approved=2&skipped=0")
    db.expire_all()
    assert [q.status.value for q in ready.questions] == ["approved", "approved", "waiting"]
    assert ready.status is ImportStatus.IN_REVIEW and one.reviewer_id == people["rev"].id
    assert "Approved: 2." in client.get(response.headers["location"] + "&lang=en").text

    # The last one: its suggested answer stays a suggestion, and the job is done.
    result = tick(client, ready, [one, three], Accept="application/json").json()
    assert result == {"done": 1, "skipped": 0}  # the first is not approved twice
    db.expire_all()
    assert ready.status is ImportStatus.DONE and db.query(IboQuestion).count() == 3
    assert [a.status for a in db.scalars(select(IboAnswer).order_by(IboAnswer.id))] == ["official", "official", "suggested"]


def test_questions_with_a_problem_are_left_out(client, db, people, ready):
    client.post(f"/creative/imports/{ready.id}/send")
    row = ready.questions[0]
    row.data = {**row.data, "stem": []}
    row.warnings = assemble.check(row.data)
    db.commit()
    sign_in(client, people["rev"])
    page = client.get(f"/creative/imports/{ready.id}").text
    box = re.search(rf'<input type="checkbox" name="question" value="{row.id}"[^>]*>', page, re.S).group(0)
    assert "data-blocked" in box and len(re.findall(r'name="question"[^>]*data-blocked', page)) == 1
    assert tick(client, ready, ready.questions, Accept="application/json").json() == {"done": 2, "skipped": 1}
    db.expire_all()
    assert row.status is ImportQuestionStatus.WAITING and ready.status is ImportStatus.IN_REVIEW


def test_the_same_source_twice_is_approved_once(client, db, people, ready):
    usabo = db.scalars(select(Olympiad).where(Olympiad.code == "USABO")).one()
    source = {"printed": "x", "olympiad_id": usabo.id, "year": 2012, "paper": "Open", "number": "8"}
    for row in ready.questions[:2]:
        row.data = {**row.data, "source": source}
    ready.is_collection, ready.status = True, ImportStatus.IN_REVIEW
    db.commit()
    sign_in(client, people["rev"])
    assert tick(client, ready, ready.questions[:2], Accept="application/json").json() == {"done": 1, "skipped": 1}
    db.expire_all()
    assert "in_archive" in [w["code"] for w in ready.questions[1].warnings]


def test_only_those_who_decide_can_approve_many(client, db, people, ready):
    assert tick(client, ready, ready.questions).status_code == 403  # not sent for review yet
    client.post(f"/creative/imports/{ready.id}/send")
    assert tick(client, ready, ready.questions).status_code == 403  # the uploader
    assert 'name="question"' not in client.get(f"/creative/imports/{ready.id}").text
    assert db.query(IboQuestion).count() == 0
