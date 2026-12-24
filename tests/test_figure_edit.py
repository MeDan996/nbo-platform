"""Editing a figure's picture with the image model (issue 44). The model is
replaced by a stand-in."""
from __future__ import annotations

import base64
import json
import re
from types import SimpleNamespace

import httpx
import openai
import pytest
from azure.core.exceptions import ClientAuthenticationError
from sqlalchemy import select

from app.config import ImageModel, _more_image_models, settings
from app.models.content import Figure, Question
from app.models.enums import Role
from app.models.media import MediaFile
from app.services import llm
from tests.conftest import make_question, make_topic, make_user, sign_in

OLD = b"\x89PNG\r\n\x1a\nold picture"
NEW = b"\x89PNG\r\n\x1a\nnew picture"


@pytest.fixture(autouse=True)
def fake_settings(monkeypatch):
    """No test may use a real key or address, whatever the machine has set."""
    monkeypatch.setattr(settings, "azure_image_endpoint", "https://example.invalid/openai/v1")
    monkeypatch.setattr(settings, "azure_image_deployment", "test-images")
    monkeypatch.setattr(settings, "azure_image_api_key", "test-key")
    monkeypatch.setattr(settings, "azure_image_name", "")
    monkeypatch.setattr(settings, "more_image_models", [])
    # The text model reads a figure's labels; off unless a test stands in for it.
    monkeypatch.setattr(settings, "azure_openai_api_key", "")


def stand_in(monkeypatch, error=None):
    sent = {}

    def edit(**request):
        sent.update(request)
        if error:
            raise error
        return SimpleNamespace(
            usage=None, data=[SimpleNamespace(b64_json=base64.b64encode(NEW).decode())]
        )

    client = SimpleNamespace(images=SimpleNamespace(edit=edit))
    monkeypatch.setattr(llm, "_image_client", lambda model: sent.update(asked=model) or client)
    return sent


def stand_in_text(monkeypatch, labels=(), error=None):
    """A text model that reads the given (original, translation) pairs."""
    sent = {}

    def create(**request):
        sent.update(request)
        if error:
            raise error
        reply = {"labels": [{"original": a, "translation": b} for a, b in labels]}
        message = SimpleNamespace(content=json.dumps(reply), refusal=None)
        return SimpleNamespace(
            model="test-text", usage=None,
            choices=[SimpleNamespace(finish_reason="stop", message=message)],
        )

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(settings, "azure_openai_api_key", "test-key")
    monkeypatch.setattr(settings, "azure_openai_endpoint", "https://example.invalid/openai/v1")
    monkeypatch.setattr(settings, "azure_openai_deployment", "test-text")
    monkeypatch.setattr(llm, "_client", lambda: client)
    return sent


@pytest.fixture()
def made(client, db):
    """An author's question with one uploaded figure, the author signed in."""
    question = make_question(db, topic=make_topic(db))
    author = make_user(db, "writer", role=Role.AUTHOR)
    question.author_id = author.id
    db.commit()
    sign_in(client, author)
    client.post(f"/creative/questions/{question.id}/figures?lang=en",
                files={"file": ("a.png", OLD, "image/png")})
    db.expire_all()  # a real request would start with a fresh session
    figure = db.scalar(select(Figure).where(Figure.question_id == question.id))
    base = f"/creative/questions/{question.id}/figures/{figure.id}"
    return SimpleNamespace(question=question, figure=figure, author=author, base=base)


def generate(client, made, **changes):
    body = {"mode": "translate", "from_locale": "en", "to_locale": "ru", "prompt": ""}
    body.update(changes)
    return client.post(f"{made.base}/generate?lang=en", json=body)


def keep(client, made, locale="ru", data=NEW):
    return client.post(f"{made.base}/keep?lang=en", data={"locale": locale},
                       files={"file": ("edit.png", data, "image/png")})


def test_a_translation_is_shown_but_not_stored(client, db, monkeypatch, made):
    sent = stand_in(monkeypatch)

    response = generate(client, made, prompt="Keep Latin names.")

    assert response.json() == {"image": "data:image/png;base64," + base64.b64encode(NEW).decode(),
                               "model": "test-images"}
    assert sent["model"] == "test-images"
    assert sent["image"] == ("figure.png", OLD, "image/png")
    assert "from English into Russian" in sent["prompt"]
    assert "Keep Latin names." in sent["prompt"]
    assert db.scalar(select(MediaFile.id).where(MediaFile.data == NEW)) is None


def test_the_text_model_words_the_translation(client, monkeypatch, made):
    read = stand_in_text(monkeypatch, [("Eyespots", "Глазки"), ("Bicyclus", "Bicyclus")])
    drawn = stand_in(monkeypatch)

    assert generate(client, made, prompt="Say eyespot, not ocellus.").status_code == 200

    system, user = read["messages"]
    assert "from English into Russian" in system["content"]
    assert user["content"][0] == {"type": "text", "text": "Say eyespot, not ocellus."}
    assert user["content"][1]["image_url"]["url"] == (
        "data:image/png;base64," + base64.b64encode(OLD).decode()
    )
    assert '"Eyespots" becomes "Глазки"' in drawn["prompt"]
    assert 'exactly as they are: "Bicyclus"' in drawn["prompt"]
    assert "Say eyespot, not ocellus." in drawn["prompt"]


def test_no_picture_is_drawn_if_the_labels_cannot_be_read(client, monkeypatch, made):
    stand_in_text(monkeypatch, error=rejected(401, None))
    drawn = stand_in(monkeypatch)

    response = generate(client, made)

    assert response.status_code == 502
    assert "Sign-in to the image model failed" in response.json()["error"]
    assert drawn == {}


def test_a_change_to_the_content_uses_the_authors_words(client, monkeypatch, made):
    sent = stand_in(monkeypatch)

    response = generate(client, made, mode="change", from_locale="ru", prompt="Remove panel 2")

    assert response.status_code == 200
    assert "Make only this change: Remove panel 2" in sent["prompt"]
    assert "Translate" not in sent["prompt"]


@pytest.mark.parametrize("changes, message", [
    ({"from_locale": "ru"}, "different language"),
    ({"to_locale": "xx"}, "could not be made"),
    ({"mode": "paint"}, "could not be made"),
    ({"mode": "change"}, "Describe what to change"),
    ({"prompt": "x" * 2001}, "too long"),
])
def test_requests_that_are_turned_away(client, monkeypatch, made, changes, message):
    sent = stand_in(monkeypatch)

    response = generate(client, made, **changes)

    assert response.status_code == 400 and message in response.json()["error"]
    assert not sent


def test_keeping_gives_one_language_its_own_picture(client, db, made):
    original = made.figure.path

    url = keep(client, made).json()["url"]

    db.refresh(made.figure)
    assert url == "/media/" + made.figure.path_for("ru") != "/media/" + original
    assert made.figure.path == original
    assert made.figure.path_for("en") == original
    assert client.get(url).content == NEW
    assert client.get("/media/" + original).content == OLD

    page = client.get(f"/creative/questions/{made.question.id}?lang=en").text
    assert url in page and "/media/" + original in page


def test_the_next_edit_starts_from_the_picture_that_language_shows(client, monkeypatch, made):
    keep(client, made)
    sent = stand_in(monkeypatch)

    generate(client, made, mode="change", from_locale="ru", prompt="Add a scale bar")

    assert sent["image"][1] == NEW


def use(client, made, version, locale="ru"):
    return client.post(f"{made.base}/use?lang=en", data={"locale": locale, "version": version})


def test_going_back_to_the_original_keeps_what_was_made(client, db, made):
    first = keep(client, made).json()

    response = use(client, made, 0)

    db.expire_all()
    assert response.json() == {"url": "/media/" + made.figure.path}
    assert made.figure.path_for("ru") == made.figure.path
    page = client.get(f"/creative/questions/{made.question.id}?lang=en").text
    assert f'data-version="{first["version"]}"' in page and first["url"] in page

    assert use(client, made, first["version"]).json() == {"url": first["url"]}
    db.expire_all()
    assert "/media/" + made.figure.path_for("ru") == first["url"]


def test_every_kept_picture_can_be_chosen_again(client, db, made):
    first = keep(client, made).json()
    second = keep(client, made, data=OLD + b" again").json()

    db.expire_all()
    assert [v.id for v in made.figure.versions_for("ru")] == [first["version"], second["version"]]
    assert "/media/" + made.figure.path_for("ru") == second["url"]
    assert use(client, made, first["version"]).status_code == 200
    db.expire_all()
    assert "/media/" + made.figure.path_for("ru") == first["url"]


def test_a_picture_of_another_language_cannot_be_chosen(client, db, made):
    russian = keep(client, made).json()

    assert use(client, made, russian["version"], locale="en").status_code == 404
    db.expire_all()
    assert made.figure.own_path("en") is None


def test_only_an_image_can_be_kept(client, db, made):
    assert keep(client, made, data=b"<html>").status_code == 400
    assert keep(client, made, locale="xx").status_code == 400
    db.refresh(made.figure)
    assert made.figure.own_path("ru") is None


def test_a_copy_of_the_question_keeps_each_languages_picture(client, db, made):
    keep(client, made)
    db.refresh(made.figure)

    client.post(f"/creative/questions/{made.question.id}/clone?lang=en")

    copy = db.scalar(select(Question).where(Question.id != made.question.id))
    assert [f.path_for("ru") for f in copy.figures] == [made.figure.path_for("ru")]
    assert [v.path for v in copy.figures[0].versions] == [made.figure.path_for("ru")]


def test_only_people_who_may_edit_the_question_can_use_it(client, db, monkeypatch, made):
    sent = stand_in(monkeypatch)
    for user in (make_user(db, "student"), make_user(db, "other", role=Role.AUTHOR)):
        sign_in(client, user)
        assert generate(client, made).status_code == 403
        assert keep(client, made).status_code == 403
        assert use(client, made, 0).status_code == 403
    assert not sent


def test_without_an_image_model_the_editor_is_switched_off(client, monkeypatch, made):
    monkeypatch.setattr(settings, "azure_image_deployment", "")

    page = client.get(f"/creative/questions/{made.question.id}?lang=en").text

    assert "Picture editing is not set up" in page
    assert generate(client, made).status_code == 503


def rejected(status, code):
    response = httpx.Response(status, request=httpx.Request("POST", "https://example.invalid"))
    error = openai.BadRequestError if status == 400 else openai.AuthenticationError
    return error("no", response=response, body={"code": code})


@pytest.mark.parametrize("error, message", [
    (ClientAuthenticationError("no credential"), "Sign-in to the image model failed"),
    (rejected(401, None), "Sign-in to the image model failed"),
    (rejected(400, "moderation_blocked"), "declined"),
    (rejected(400, "invalid_size"), "could not be made"),
])
def test_a_failure_is_explained(client, monkeypatch, made, error, message):
    stand_in(monkeypatch, error=error)

    response = generate(client, made)

    assert response.status_code == 502 and message in response.json()["error"]


# --------------------------------------------------------------------------- #
# Choosing the model (issue 45)
# --------------------------------------------------------------------------- #
SECOND = ImageModel("Sunburst", "https://second.invalid/openai/v1", "gpt-image-x", "second-key")


def test_the_author_chooses_the_model(client, monkeypatch, made):
    monkeypatch.setattr(settings, "more_image_models", [SECOND])
    sent = stand_in(monkeypatch)
    page = client.get(f"/creative/questions/{made.question.id}?lang=en").text
    picker = re.search(r'<select id="figure-model">.*?</select>', page, re.S).group(0)
    assert re.findall(r'value="([^"]+)"', picker) == ["test-images", "Sunburst"]
    assert "second-key" not in page and "second.invalid" not in page

    assert generate(client, made, model="Sunburst").json()["model"] == "Sunburst"
    assert sent["asked"] == SECOND and sent["model"] == "gpt-image-x"
    assert generate(client, made).json()["model"] == "test-images"  # the first is the usual one


def test_a_model_that_is_gone_is_not_replaced_silently(client, monkeypatch, made):
    sent = stand_in(monkeypatch)
    response = generate(client, made, model="Sunburst")
    assert response.status_code == 400 and "no longer available" in response.json()["error"]
    assert not sent


def test_a_model_has_its_own_address_and_key():
    client = llm._image_client(SECOND)
    assert str(client.base_url) == "https://second.invalid/openai/v1/" and client.api_key == "second-key"


@pytest.mark.parametrize("env, expected", [
    ({}, []),
    # On the same resource the first model's address and key are used.
    ({"2_DEPLOYMENT": "b"}, [ImageModel("b", "https://one/openai/v1", "b", "key-1")]),
    # The address as Azure's page shows it.
    ({"2_DEPLOYMENT": "b", "2_NAME": "Bee", "2_ENDPOINT": "https://two/openai/v1/images/generations", "2_API_KEY": "key-2"},
     [ImageModel("Bee", "https://two/openai/v1", "b", "key-2")]),
    # A key is never sent to an address it was not given for.
    ({"3_DEPLOYMENT": "c", "3_ENDPOINT": "https://three/openai/v1"}, [ImageModel("c", "https://three/openai/v1", "c", "")]),
    ({"2_ENDPOINT": "https://two/openai/v1"}, []),
])
def test_more_models_come_from_the_environment(monkeypatch, env, expected):
    for n in range(2, 10):
        for name in ("DEPLOYMENT", "NAME", "ENDPOINT", "API_KEY"):
            monkeypatch.delenv(f"AZURE_IMAGE_{n}_{name}", raising=False)
    for name, value in env.items():
        monkeypatch.setenv(f"AZURE_IMAGE_{name}", value)
    assert _more_image_models("https://one/openai/v1", "key-1") == expected


# --------------------------------------------------------------------------- #
# Showing the change with a drawing (issue 47)
# --------------------------------------------------------------------------- #
DRAWN = b"\x89PNG\r\n\x1a\na drawing"
SKETCH = "data:image/png;base64," + base64.b64encode(DRAWN).decode()


@pytest.mark.parametrize("kind, words", [("over", "marks the author drew"), ("blank", "a rough sketch by the author")])
def test_a_drawing_goes_along_with_the_picture(client, monkeypatch, made, kind, words):
    sent = stand_in(monkeypatch)
    response = generate(client, made, mode="change", from_locale="ru", prompt="Move it", sketch_kind=kind, sketch=SKETCH)
    assert response.status_code == 200
    assert sent["image"] == [("figure.png", OLD, "image/png"), ("sketch.png", DRAWN, "image/png")]
    assert words in sent["prompt"] and "The author explains: Move it" in sent["prompt"]


def test_a_drawing_can_speak_for_itself(client, monkeypatch, made):
    sent = stand_in(monkeypatch)
    assert generate(client, made, mode="change", from_locale="ru", sketch_kind="over", sketch=SKETCH).status_code == 200
    assert "The author explains" not in sent["prompt"]


@pytest.mark.parametrize("changes", [
    {"sketch": ""}, {"sketch": "data:image/png;base64,%%%"}, {"sketch_kind": "other"},
    {"sketch": "data:image/png;base64," + base64.b64encode(b"<svg>").decode()},
    {"sketch": SKETCH.replace("png", "svg+xml")},
])
def test_something_that_is_not_a_drawing_is_refused(client, monkeypatch, made, changes):
    sent = stand_in(monkeypatch)
    body = {"mode": "change", "from_locale": "ru", "prompt": "x", "sketch_kind": "over", "sketch": SKETCH, **changes}
    response = generate(client, made, **body)
    assert response.status_code == 400 and "drawing could not be read" in response.json()["error"]
    assert not sent


def test_a_translation_takes_no_drawing(client, monkeypatch, made):
    sent = stand_in(monkeypatch)
    assert generate(client, made, sketch_kind="over", sketch=SKETCH).status_code == 200
    assert sent["image"] == ("figure.png", OLD, "image/png")


@pytest.mark.parametrize("lang", ["en", "ru", "ky"])
def test_the_drawing_pad_is_translated(client, made, lang):
    page = client.get(f"/creative/questions/{made.question.id}?lang={lang}").text
    assert page.count("data-tool=") == 9 and not re.search(r"\bsketch\.[a-z_]+(?!\.?js)\b(?<!sketch\.js)", page)
