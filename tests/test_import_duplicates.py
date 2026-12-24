"""Finding questions that are already there under another name (stage 4)."""
from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.archive import IboQuestionElement
from app.models.enums import ImportStatus
from app.models.imports import ImportJob
from app.services.imports import similar
from tests.conftest import sign_in
from tests.test_archive_olympiads import add_item, make_paper
from tests.test_imports import (  # noqa: F401  (fixtures)
    block, confirm, fake_settings, model, people, question, tick, upload, work,
)

LIGHT = ["the light reactions alone.", "the Calvin cycle alone.", "both the light reactions and the Calvin cycle.",
         "neither the light reactions nor the Calvin cycle."]
DIVING = "Sperm whales can dive for over an hour. Which adaptation contributes most to the length of their dives?"
OXYGEN = ["a large store of oxygen in the muscles", "a fast heart rate during the dive", "very large lungs"]


def asked(stem, options):
    return {"stem": [{"kind": "text", "text": stem}],
            "items": [{"text": "", "options": [{"text": o} for o in options]}]}


def alike(a, b) -> bool:
    index = similar.Index()
    index.add({"kind": "archive", "id": 1, "label": "x"}, similar.runs_of(a))
    return bool(index.like(similar.runs_of(b)))


@pytest.mark.parametrize("stem, options", [
    (DIVING, OXYGEN),
    (DIVING.upper().replace(".", " –"), list(reversed(OXYGEN))),
    (DIVING.replace("whales", "<i>whales</i>").replace("Which", "Whіch"), OXYGEN),  # a Cyrillic letter, a tag
    ("In the deep sea, " + DIVING, OXYGEN[:2] + ["none of these"]),
])
def test_copies_are_found(stem, options):
    assert alike(asked(DIVING, OXYGEN), asked(stem, options))


@pytest.mark.parametrize("a, b", [
    # One list of options, different questions.
    (asked("In a cyanobacterium, the reactions that produce NADPH occur in", LIGHT),
     asked("Reactions that require carbon dioxide take place in", LIGHT)),
    (asked("Chromatids are separated.", LIGHT), asked("Chromosomes line up.", LIGHT)),
    # One set phrase, different options.
    (asked("Which statement is true?", OXYGEN), asked("Which statement is true?", LIGHT)),
    (asked("What is X?", ["1", "2"]), asked("What is X?", ["1", "2"])),  # too little to go by
    (asked("", []), asked("", [])),
])
def test_different_questions_are_not(a, b):
    assert not alike(a, b)


@pytest.fixture()
def job(client, db, model, people, work):
    """1 is in the archive as another paper's question; 3 repeats 2."""
    old = make_paper(db, "BBO", 2009, "Round 1", number=7)
    db.add(IboQuestionElement(question_id=old.id, position=0, role="paragraph", lang="en", text=DIVING, attrs={}))
    add_item(db, old, "single_choice", "", {"option": "A"}, options=OXYGEN)

    def one(number, stem, options):
        made = question(number, answer="A", stem=[block(stem)])
        made["items"][0]["options"] = [{"label": "ABCD"[i], "text": o} for i, o in enumerate(options)]
        return made

    nadph = "In a cyanobacterium, the reactions that produce NADPH occur in"
    model.replies["questions"] = {"questions": [one(1, DIVING, OXYGEN), one(2, nadph, LIGHT), one(3, nadph + ":", LIGHT)]}
    sign_in(client, people["boss"])
    upload(client)
    work()
    job = db.scalars(select(ImportJob)).one()
    confirm(client, db, job)
    work()
    return job


def test_duplicates_are_pointed_out(client, db, job):
    one, two, three = job.questions
    assert [(s["kind"], s["label"], s["score"]) for s in one.data["similar"]] == [("archive", "BBO 2009 Round 1 Q. 7", 100)]
    assert two.data["similar"] == [] and two.warnings == []  # of two copies the first stays clean
    assert [(s["kind"], s["id"]) for s in three.data["similar"]] == [("import", two.id)]
    page = client.get(f"/creative/imports/{job.id}/questions/{one.id}?lang=en").text
    assert "Nearly the same wording" in page and f'/creative/archive/{one.data["similar"][0]["id"]}' in page
    assert "Looks like a duplicate (BBO 2009 Round 1 Q. 7, 100%)" in client.get(f"/creative/imports/{job.id}?lang=en").text


def test_duplicates_are_rejected_together(client, db, job):
    client.post(f"/creative/imports/{job.id}/send")
    page = client.get(f"/creative/imports/{job.id}?lang=en").text
    assert "Tick duplicates" in page and page.count("data-similar\n") == 2
    one, two, three = job.questions
    response = tick(client, job, [one, three], {"action": "reject"})
    assert response.headers["location"].endswith("?rejected=2&skipped=0")
    assert "Rejected: 2." in client.get(response.headers["location"] + "&lang=en").text
    db.expire_all()
    assert [q.status.value for q in job.questions] == ["rejected", "waiting", "rejected"]
    # A resemblance is a warning, not a ban.
    client.post(f"/creative/imports/{job.id}/questions/{three.id}", data={"action": "reopen"})
    assert tick(client, job, [two, three], Accept="application/json").json() == {"done": 2, "skipped": 0}
    db.expire_all()
    assert job.status is ImportStatus.DONE


def test_the_archive_is_looked_at_again_when_sent_for_review(client, db, job):
    row = job.questions[1]
    assert row.data["similar"] == []
    new = make_paper(db, "BBO", 2010, "Round 1", number=1)
    db.add(IboQuestionElement(question_id=new.id, position=0, role="paragraph", lang="en",
                              text=row.data["stem"][0]["text"], attrs={}))
    add_item(db, new, "single_choice", "", {"option": "A"}, options=LIGHT)
    client.post(f"/creative/imports/{job.id}/send")
    db.refresh(row)
    assert row.data["similar"][0]["label"] == "BBO 2010 Round 1 Q. 1"
