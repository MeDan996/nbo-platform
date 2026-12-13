"""Text formatting in the question editor (issue 43)."""
from __future__ import annotations

from app.models.enums import Role
from app.services.markup import plain, render
from tests.conftest import make_question, make_topic, make_user, sign_in


def test_underline_and_strikethrough_render():
    out = render("<u>under</u> and ~~gone~~")
    assert "<u>under</u>" in out and "<s>gone</s>" in out


def test_strikethrough_and_subscript_do_not_get_in_each_others_way():
    assert "H<sub>2</sub>O" in render("H~2~O")
    assert "<s>CO<sub>2</sub></s>" in render("~~CO~2~~~")


def test_bold_italic_nests_properly():
    assert "<strong><em>both</em></strong>" in render("***both***")


def test_only_the_bare_underline_tag_is_let_through():
    out = render('<u onclick="alert(1)">x</u> <script>y</script>')
    assert "<u onclick" not in out and "<script>" not in out


def test_excerpts_drop_the_new_marks():
    assert plain("<u>under</u> ~~gone~~ **bold**") == "under gone bold"


def test_editor_has_the_toolbar_and_labelled_instructions(client, db):
    question = make_question(db, topic=make_topic(db))
    author = make_user(db, "writer", role=Role.AUTHOR)
    question.author_id = author.id
    db.commit()
    sign_in(client, author)

    page = client.get(f"/creative/questions/{question.id}?lang=en").text

    assert "Formatting instructions" in page
    for name in ("bold", "italic", "underline", "strikethrough"):
        assert f'data-format="{name}"' in page
    assert "static/js/format-toolbar.js" in page
