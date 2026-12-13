"""The editor's translate button (issue 42). Claude is replaced by a stand-in."""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from app.config import settings
from app.models.enums import Role
from app.services import translation
from tests.conftest import make_question, make_topic, make_user, sign_in


@pytest.fixture(autouse=True)
def fake_key(monkeypatch):
    """No test may use a real key, whatever the machine running it has set."""
    monkeypatch.setattr(settings, "anthropic_api_key", "test-key")


def answer_with(monkeypatch, reply=None, stop_reason="end_turn"):
    """Stand in for the API. By default every text comes back marked "ru: "."""
    sent = {}

    @contextmanager
    def stream(**request):
        sent.update(request)
        asked = json.loads(request["messages"][0]["content"])["fields"]
        text = reply if reply is not None else json.dumps(
            {"fields": [{"key": f["key"], "text": "ru: " + f["text"]} for f in asked]}
        )
        message = SimpleNamespace(
            stop_reason=stop_reason,
            model=request["model"],
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            content=[SimpleNamespace(type="text", text=text)],
        )
        yield SimpleNamespace(get_final_message=lambda: message)

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(stream=stream)))
    monkeypatch.setattr(translation, "_client", lambda: client)
    return sent


def test_every_box_comes_back_under_its_own_key(monkeypatch):
    sent = answer_with(monkeypatch)

    result = translation.translate({"stem": "Water", "st__1__text": "A"}, "en", "ru")

    assert result == {"stem": "ru: Water", "st__1__text": "ru: A"}
    assert sent["model"] == "claude-opus-5-5"
    assert "from English into Russian" in sent["system"]


@pytest.mark.parametrize("reply, stop_reason, reason", [
    (None, "refusal", "refused"),
    (None, "max_tokens", "too_long"),
    ('{"fields": []}', "end_turn", "failed"),
    ("not json", "end_turn", "failed"),
])
def test_a_reply_that_cannot_be_used_is_an_error(monkeypatch, reply, stop_reason, reason):
    answer_with(monkeypatch, reply=reply, stop_reason=stop_reason)

    with pytest.raises(translation.TranslationError) as raised:
        translation.translate({"stem": "Water"}, "en", "ru")

    assert raised.value.reason == reason


def authored(db):
    question = make_question(db, topic=make_topic(db))
    author = make_user(db, "writer", role=Role.AUTHOR)
    question.author_id = author.id
    db.commit()
    return question, author


def ask(client, question, fields=None, source="en", target="ru"):
    return client.post(
        f"/creative/questions/{question.id}/translate?lang=en",
        json={"source": source, "target": target,
              "fields": {"stem": "Water"} if fields is None else fields},
    )


def test_the_author_gets_translations_and_nothing_is_saved(client, db, monkeypatch):
    answer_with(monkeypatch)
    question, author = authored(db)
    sign_in(client, author)

    response = ask(client, question, {"stem": "Water", "title": "  "})

    assert response.json() == {"fields": {"stem": "ru: Water"}}
    db.refresh(question)
    assert {t.stem for t in question.translations} == {"Stem"}


@pytest.mark.parametrize("arguments, message", [
    ({"target": "en"}, "two different languages"),
    ({"target": "xx"}, "two different languages"),
    ({"fields": {"stem": " "}}, "no text"),
    ({"fields": {"password": "x"}}, "failed"),
    ({"fields": {"stem": "x" * (translation.MAX_CHARS + 1)}}, "too much text"),
])
def test_requests_that_are_turned_away(client, db, monkeypatch, arguments, message):
    sent = answer_with(monkeypatch)
    question, author = authored(db)
    sign_in(client, author)

    response = ask(client, question, **arguments)

    assert response.status_code == 400 and message in response.json()["error"]
    assert not sent


def test_only_people_who_may_edit_the_question_can_spend_on_it(client, db, monkeypatch):
    sent = answer_with(monkeypatch)
    question, _ = authored(db)
    for user in (make_user(db, "student"), make_user(db, "other", role=Role.AUTHOR)):
        sign_in(client, user)
        assert ask(client, question).status_code == 403
    assert not sent


def test_without_a_key_the_button_is_switched_off(client, db, monkeypatch):
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    question, author = authored(db)
    sign_in(client, author)

    page = client.get(f"/creative/questions/{question.id}?lang=en").text

    assert "data-translate-go\n            disabled" in page
    assert "not set up" in page
    assert ask(client, question).status_code == 503


def test_the_editor_offers_to_translate_into_another_language(client, db):
    question, author = authored(db)
    sign_in(client, author)

    page = client.get(f"/creative/questions/{question.id}?lang=en").text

    assert 'id="translate-from"' in page and "static/js/translate.js" in page
    assert "data-translate-go\n            >" in page
