"""Importing Word files, Canvas exports, photos, and collections (issue 46)."""
from __future__ import annotations

import io
import json
import zipfile

import pymupdf
import pytest
from sqlalchemy import select

from app.models.archive import IboExam, IboQuestion, Olympiad
from app.models.enums import ImportStatus, Role
from app.models.imports import ImportJob, ImportPicture, ImportTask
from app.services.archive_templates import build_draft
from app.services.imports import assemble, documents, readers
from tests.conftest import sign_in
from tests.test_archive_olympiads import make_paper
from tests.test_imports import (  # noqa: F401  (fixtures)
    PLAN, block, confirm, decide, entry, fake_settings, make_pdf, model, people, question, upload, work,
)

NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
      'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
      'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
      'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006"')


def png(colour=(200, 30, 30), size=40) -> bytes:
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, size, size), False)
    pix.set_rect(pix.irect, colour)
    return pix.tobytes("png")


def run(text, props=""):
    return f'<w:r><w:rPr>{props}</w:rPr><w:t xml:space="preserve">{text}</w:t></w:r>'


def para(*runs, num=None, level=0):
    rule = f'<w:pPr><w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="{num}"/></w:numPr></w:pPr>' if num else ""
    return f"<w:p>{rule}{''.join(r if r.startswith('<') else run(r) for r in runs)}</w:p>"


def table(*rows):
    return "<w:tbl>" + "".join(
        "<w:tr>" + "".join(f"<w:tc>{para(c)}</w:tc>" for c in row) + "</w:tr>" for row in rows) + "</w:tbl>"


def word(*body, media=None) -> bytes:
    level = '<w:lvl w:ilvl="{}"><w:start w:val="1"/><w:numFmt w:val="{}"/><w:lvlText w:val="{}"/></w:lvl>'
    rule = level.format(0, "decimal", "%1)") + level.format(1, "upperLetter", "%2.")
    numbering = "".join(f'<w:abstractNum w:abstractNumId="{n}">{rule}</w:abstractNum>' for n in (1, 2))
    numbering += "".join(f'<w:num w:numId="{n}"><w:abstractNumId w:val="{n}"/></w:num>' for n in (1, 2))
    media = media or {}
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", f'<w:document {NS}><w:body>{"".join(body)}</w:body></w:document>')
        z.writestr("word/numbering.xml", f"<w:numbering {NS}>{numbering}</w:numbering>")
        z.writestr("word/_rels/document.xml.rels", "<Relationships>" + "".join(
            f'<Relationship Id="{n.split(".")[0]}" Target="media/{n}"/>' for n in media) + "</Relationships>")
        for name, data in media.items():
            z.writestr(f"word/media/{name}", data)
    return out.getvalue()


def picture(name, over=""):
    box = f"<w:txbxContent>{para(over)}</w:txbxContent>" if over else ""
    drawn = f'<w:drawing><a:blip r:embed="{name}"/>{box}</w:drawing>'
    # Word writes drawings twice, the second time for old programs.
    return f"<w:r><mc:AlternateContent><mc:Choice>{drawn}</mc:Choice><mc:Fallback>{drawn}</mc:Fallback></mc:AlternateContent></w:r>"


# --------------------------------------------------------------------------- #
# Word
# --------------------------------------------------------------------------- #
def test_word_text_numbers_and_formatting():
    document = documents.read_word(word(
        para("CELLS: USABO"),
        para("2012 – S – 008 (USABO)", num=1),
        para("What is ", run("E. co", "<w:i/>"), run("li", "<w:i/>"), " in CO", run("2", '<w:vertAlign w:val="subscript"/>'), "?"),
        para("Red", num=1, level=1), para(run("Green", '<w:highlight w:val="yellow"/>'), num=1, level=1),
        para(run("Blue", '<w:color w:val="C00000"/>'), num=1, level=1), para(run("Navy", '<w:color w:val="002060"/>'), num=1, level=1),
        para("Second", num=1), para("Third", num=1), para("Another list", num=2), para("", num=2), para("Goes on", num=2),
    ))
    assert document.blocks[0]["text"].split("\n") == [
        "CELLS: USABO", "[L1] 1) 2012 – S – 008 (USABO)", "What is <i>E. coli</i> in CO<sub>2</sub>?",
        "A. Red", "B. [[Green]]", "C. [[Blue]]", "D. Navy", "[L1] 2) Second", "[L1] 3) Third",
        "[L2] 1) Another list", "[L2] 2) Goes on"]
    assert "L1: 3 numbered paragraphs, blocks 1-1; before it: CELLS: USABO" in document.outline


def test_word_pictures():
    document = documents.read_word(word(
        para("Look", picture("one", over="A")), para(picture("two")), para(picture("one")), para(picture("lost")),
        media={"one.png": png(), "two.emf": b"\x01\x00\x00\x00 not readable"}))
    assert document.blocks[0]["text"].split("\n") == [
        "Look", "[picture 1]", "(written over the picture: A)", "[picture that cannot be read: a Windows drawing]",
        "[picture 1]", "[picture that cannot be read]"]
    assert len(document.pictures) == 1 and document.pictures[0].startswith(b"\x89PNG")


def test_long_word_files_are_cut_at_questions_and_keep_their_headings():
    questions = [para(f"Question {n} " + "x" * 400, num=1) for n in range(60)]
    key = table(["Key – Part 1"], *[[str(n), "A" + "y" * 300] for n in range(60)])
    blocks = documents.read_word(word(para("Heading one"), *questions, key)).blocks
    assert len(blocks) > 5
    first_key = next(i for i, b in enumerate(blocks) if "Key – Part 1 |" in b["text"])
    assert all(b["clean"] and "[L1]" in b["text"][:60] for b in blocks[1:first_key])
    # The table goes on in the next block, which says whose answers these are.
    assert blocks[first_key + 1]["text"].startswith("(above this:") and "Key – Part 1" in blocks[first_key + 1]["text"][:200]
    assert not blocks[first_key + 1]["clean"]


@pytest.mark.parametrize("bad", ["<!DOCTYPE x [<!ENTITY a 'b'>]>", "<broken"])
def test_dangerous_or_broken_word_files_are_refused(bad):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("word/document.xml", bad)
    with pytest.raises(readers.UnreadableFile):
        readers.read_blocks("docx", out.getvalue())


# --------------------------------------------------------------------------- #
# Canvas and photos
# --------------------------------------------------------------------------- #
CANVAS = """<questestinterop xmlns="http://www.imsglobal.org/xsd/ims_qtiasiv1p2"><assessment title="Cells quiz"><section>
<item ident="q1"><itemmetadata><qtimetadata>
 <qtimetadatafield><fieldlabel>question_type</fieldlabel><fieldentry>multiple_choice_question</fieldentry></qtimetadatafield>
 <qtimetadatafield><fieldlabel>points_possible</fieldlabel><fieldentry>2.0</fieldentry></qtimetadatafield></qtimetadata></itemmetadata>
 <presentation><material><mattext texttype="text/html">&lt;p&gt;What is &lt;em&gt;X&lt;/em&gt; &amp;amp; Y?&lt;img src="%24IMS-CC-FILEBASE%24/pics/a%20b.png?canvas=1"&gt;&lt;/p&gt;</mattext></material>
 <response_lid ident="r"><render_choice>
  <response_label ident="11"><material><mattext>Root</mattext></material></response_label>
  <response_label ident="22"><material><mattext>Leaf</mattext></material></response_label></render_choice></response_lid></presentation>
 <resprocessing><respcondition><conditionvar><varequal respident="r">22</varequal></conditionvar><setvar action="Set">100</setvar></respcondition>
  <respcondition><conditionvar><varequal respident="r">11</varequal></conditionvar><setvar action="Set">0</setvar></respcondition></resprocessing>
 <itemfeedback ident="general_fb"><flow_mat><material><mattext>Because.</mattext></material></flow_mat></itemfeedback></item>
</section></assessment></questestinterop>"""


def test_canvas_exports():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("imsmanifest.xml", "<manifest/>")
        z.writestr("g1/g1.xml", CANVAS)
        z.writestr("web_resources/pics/a b.png", png())
    document = readers.read_blocks("canvas", out.getvalue())
    number, _, text = document.blocks[0]["text"].partition(". ")
    item = json.loads(text)
    assert number == "1" and item["quiz"] == "Cells quiz" and item["points"] == "2.0"
    assert item["text"] == "What is <i>X</i> & Y? [picture 1]" and len(document.pictures) == 1
    assert item["parts"][0]["options"] == ["Root", "Leaf"]
    assert item["right answers"] == ["Leaf"] and item["comments"] == ["Because."]


def test_photos_become_the_pages_of_one_paper(client, db, model, people, work):
    sign_in(client, people["author"])
    assert upload(client, ("p2.png", png((0, 0, 200), 900)), ("p1.jpg", png((200, 0, 0), 900))).status_code == 303
    job = db.scalars(select(ImportJob)).one()
    [file] = job.files
    assert (file.kind, file.page_count, file.filename) == ("pdf", 2, "p1.jpg (+1)")
    first = pymupdf.Pixmap(readers.pages_of(file.data, 1, 1)[0].image)
    assert first.pixel(50, 50)[0] > 150  # the red one, p1, comes first
    work()
    # There is no text to plan from, so every page is shown.
    assert [c for c, _ in model.asked[0][3]] == ["File 1, page 1:", "File 1, page 2:"]


def test_a_figure_on_a_scan_is_not_blown_up_to_the_whole_page():
    scan = readers.photos_to_pdf([png(size=1200)])
    assert readers.snap_box(scan, 1, [0, 0, 1000, 600]) == [0, 0, 1000, 600]


# --------------------------------------------------------------------------- #
# Collections
# --------------------------------------------------------------------------- #
SOURCES = [{"printed": "ЭАБО", "code": "IBO", "olympiad_id": 1, "papers": {}},
           {"printed": "USABO", "code": "USABO", "olympiad_id": 2, "papers": {"S": "Semifinal"}},
           {"printed": "Campbell", "code": "", "olympiad_id": None, "papers": {}}]


def source(olympiad="", year=0, paper="", number="", printed=None):
    return {"printed": f"{year} – {paper} – {number} ({olympiad})" if printed is None else printed,
            "olympiad": olympiad, "year": year, "paper": paper, "number": number}


@pytest.mark.parametrize("raw, expected", [
    (source("USABO", 2012, "S", "008"), (2, 2012, "Semifinal", "8")),
    (source("ЭАБО", 2005, "А", "056"), (1, 2005, "A", "56")),  # a Cyrillic А
    (source("эабо ", 2015, "1", "7"), (1, 2015, "A", "7")),
    (source("ЭАБО", 2005, "A", "076-84"), (1, 2005, "A", "76")),
    (source("ЭАБО", 0, "A", "7"), (None, None, "A", "7")),
    (source("BBO", 2010, "", "3"), (None, 2010, "Main", "3")),
    (source("Campbell", 2010, "", "3"), None),
    (source(printed=""), None),
])
def test_sources_are_understood(raw, expected):
    found = assemble.resolve_source(raw, SOURCES)
    assert (found and (found["olympiad_id"], found["year"], found["paper"], found["number"])) == expected


def test_answers_find_their_question_by_part_or_by_source():
    batches = [(1, 1, 1, {"questions": [
        question(1, part="06 ЭАБО [L44]"), question(1, part="Бөлүк 06 – ВОБ"),
        question(2, part="06 ВОБ", source=source("ВОБ", 2007, "A", "085"))]})]
    found = [q for _, q in assemble.put_together(batches, [
        entry(1, "С", part="Бөлүк 06 ЭАБО"),  # a Cyrillic С
        entry(1, "B", part="06 ВОБ [L21]"),
        entry("", "A", source="2007 – А – 085 (ВОБ)", explanation="Sum")], SOURCES)]
    assert [assemble.answer_value(q["items"][0]) for q in found] == [{"option": "C"}, {"option": "B"}, {"option": "A"}]
    assert found[2]["items"][0]["explanation"] == "Sum" and found[0]["label"] == "06 ЭАБО 1"


@pytest.fixture()
def collection(client, db, model, people, work):
    """A Word file: a USABO question, one the archive has, and one from a textbook."""
    make_paper(db, "USABO", 2010, "Open", number=5)
    data = word(
        para("2012 – S – 008 (USABO)", num=1), para("First?", picture("one", over="X")),
        para("2010 – O – 005 (USABO)", num=1), para("Second?"), para("Third, from a book?", num=1), para(picture("two")),
        table(["Answers"], ["1", "A"], ["2", "B"], ["3", "C"]), media={"one.png": png(), "two.emf": b"x"})
    model.replies["plan"] = {
        **PLAN, "files": [{"file": 1, "role": "questions", "language": "en", "summary": "A collection", "answers_from": 0}],
        "is_collection": True, "olympiad": "other", "year": 0, "paper": "Cell theory",
        "sources": [{"printed": "USABO", "olympiad": "USABO", "name": "USA Biolympiad",
                     "papers": [{"mark": "S", "meaning": "Semifinal"}, {"mark": "O", "meaning": "Open"}]},
                    {"printed": "ВОБ", "olympiad": "other", "name": "All-Russian Olympiad", "papers": []}]}
    model.replies["questions"] = {"questions": [
        question(1, answer="A", source=source("USABO", 2012, "S", "008"),
                 stem=[block("First?"), block(kind="figure", picture=1)]),
        question(2, answer="B", source=source("USABO", 2010, "O", "005"), language="ru"),
        question(3, answer="C", stem=[block("Third, from a book?"), block(kind="figure")])]}
    sign_in(client, people["boss"])
    assert upload(client, ("cells.docx", data)).status_code == 303
    work()
    job = db.scalars(select(ImportJob)).one()
    page = client.get(f"/creative/imports/{job.id}?lang=en").text
    assert "Names used in the collection" in page and "Add “ВОБ” as a new olympiad" in page
    textbooks = Olympiad(code="Textbooks", name="Textbooks")
    db.add(textbooks)
    db.commit()
    usabo = db.scalars(select(Olympiad.id).where(Olympiad.code == "USABO")).one()
    response = confirm(client, db, job, is_collection="1", olympiad_id=textbooks.id, year=2020, paper_code="Cells",
                       source__0=usabo, source__0__paper__0="Semifinal", source__0__paper__1="Open", source__1="new")
    assert response.status_code == 303
    work()
    return job


def test_a_collection_from_file_to_archive(client, db, model, people, collection):
    job = collection
    assert job.status is ImportStatus.READY
    asked = next(a for a in model.asked if a[0] == "questions")
    assert "USABO, ВОБ" in asked[2] and [c for c, _ in asked[3]] == ["[picture 1]:"]
    assert db.scalars(select(Olympiad.name).where(Olympiad.code == "ВОБ")).one() == "All-Russian Olympiad"
    assert [[w["code"] for w in q.warnings] for q in job.questions] == [["picture_labels"], ["in_archive"], ["picture_missing"]]

    client.post(f"/creative/imports/{job.id}/send")
    first, second, third = job.questions
    page = client.get(f"/creative/imports/{job.id}/questions/{first.id}?lang=en").text
    assert "/pictures/1.png" in page and "2012 – S – 008 (USABO)" in page
    assert client.get(f"/creative/imports/{job.id}/files/{job.files[0].id}/pictures/1.png").content.startswith(b"\x89PNG")
    assert client.get(f"/creative/imports/{job.id}/questions/{first.id}/figures/1.png").content.startswith(b"\x89PNG")

    decide(client, first, "approve")
    # What the archive has already, or lacks its picture, cannot be approved as it is.
    for row in (second, third):
        assert decide(client, row, "approve").headers["location"].endswith("?blocked=1")
    decide(client, second, "reject")
    form = {"stem__0": "Third?", "item__0__type": "single_choice", "item__0__answer": "C", "language": "ky", "number": "3",
            "action": "approve", **{f"item__0__opt__{n}__label": o for n, o in enumerate("ABC")},
            **{f"item__0__opt__{n}__text": f"Option {o}" for n, o in enumerate("ABC")}}
    url = f"/creative/imports/{job.id}/questions/{third.id}"
    bad = client.post(url, data=form, files={"stem__1__file": ("x.png", b"not a picture")}, follow_redirects=False)
    assert bad.headers["location"].endswith("?bad_picture=1")
    client.post(url, data=form, files={"stem__1__file": ("x.png", png((0, 0, 200)))})
    db.expire_all()
    assert job.status is ImportStatus.DONE

    usabo = db.scalars(select(IboExam).join(Olympiad).where(Olympiad.code == "USABO", IboExam.year == 2012)).one()
    [stored] = usabo.questions
    assert (usabo.paper_code, stored.number, stored.label, stored.language) == ("Semifinal", 8, "Q. 8", "en")
    assert stored.elements[1].asset.data.startswith(b"\x89PNG")
    book = db.scalars(select(IboQuestion).join(IboExam).where(IboExam.paper_code == "Cells")).one()
    assert (book.number, book.language) == (3, "ky") and book.elements[1].asset is not None
    draft = build_draft(db, stored, people["boss"].id)
    assert draft.source_ref == "USABO 2012 Semifinal Q. 8" and "usabo-2012" in draft.tags


def test_a_source_can_be_corrected_in_review(client, db, collection):
    row = collection.questions[1]
    decide(client, row, "save", source_number="6")
    db.refresh(row)
    assert row.data["source"]["number"] == "6" and row.data["in_archive"] is None and row.warnings == []
    decide(client, row, "save", source_year="20")
    db.refresh(row)
    assert [w["code"] for w in row.warnings] == ["source_unclear"]
    decide(client, row, "save", source_olympiad="")
    db.refresh(row)
    assert row.data["source"] is None and row.warnings == []


def test_only_reviewers_add_olympiads_from_a_plan(client, db, model, people, work):
    model.replies["plan"] = {**PLAN, "is_collection": True, "sources": [
        {"printed": "ВОБ", "olympiad": "other", "name": "x", "papers": []}]}
    sign_in(client, people["author"])
    upload(client)
    work()
    job = db.scalars(select(ImportJob)).one()
    assert "as a new olympiad" not in client.get(f"/creative/imports/{job.id}?lang=en").text
    confirm(client, db, job, is_collection="1", source__0="new")
    db.refresh(job)
    assert job.sources[0]["olympiad_id"] is None
    assert db.scalars(select(Olympiad).where(Olympiad.code == "ВОБ")).first() is None


def test_answers_after_the_questions_in_one_file(client, db, model, people, work):
    model.replies["questions"] = lambda system, user: {"questions": [question(1), question(2, page=2)] if "pages 1 to" in system else []}
    model.replies["answers"] = {"answers": [entry(1, "A"), entry(2, "B")]}
    sign_in(client, people["author"])
    upload(client, ("all.pdf", make_pdf(["1. One?"], ["2. Two?", "Answers", "1 A"], ["2 B"])))
    work()
    job = db.scalars(select(ImportJob)).one()
    confirm(client, db, job, **{f"answers_from__{job.files[0].id}": "2"})
    specs = [(t.kind.value, t.spec.get("first"), t.spec.get("last")) for t in db.scalars(select(ImportTask).order_by(ImportTask.id))][1:]
    assert specs == [("questions", 1, 2), ("answers", 2, 3)]
    work()
    assert [q.data["items"][0]["answer"] for q in job.questions] == ["A", "B"]


def test_pictures_go_with_the_import(client, db, collection):
    assert db.query(ImportPicture).count() == 1
    client.post(f"/creative/imports/{collection.id}/delete")
    assert db.query(ImportPicture).count() == 0


@pytest.mark.parametrize("lang", ["en", "ru", "ky"])
def test_collection_pages_are_translated(client, db, model, people, work, lang):
    model.replies["plan"] = {**PLAN, "is_collection": True, "sources": [
        {"printed": "ВОБ", "olympiad": "other", "name": "x", "papers": [{"mark": "A", "meaning": "A"}]}]}
    sign_in(client, people["boss"])
    upload(client)
    work()
    job = db.scalars(select(ImportJob)).one()
    import re
    assert not re.search(r"\bimport\.[a-z_]+", client.get(f"/creative/imports/{job.id}?lang={lang}").text)
