"""The editor's translate button (issue 42). The model is replaced by a stand-in."""
from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.config import settings
from app.models.enums import Role
from app.services import llm, translation
from tests.conftest import make_question, make_topic, make_user, sign_in


@pytest.fixture(autouse=True)
def fake_settings(monkeypatch):
    """No test may use a real key or address, whatever the machine has set."""
    monkeypatch.setattr(settings, "azure_openai_api_key", "test-key")
    monkeypatch.setattr(settings, "azure_openai_endpoint", "https://example.invalid/openai/v1")
    monkeypatch.setattr(settings, "azure_openai_deployment", "test-deployment")


def stand_in(monkeypatch, create):
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(llm, "_client", lambda: client)


def answer_with(monkeypatch, reply=None, finish_reason="stop", refusal=None):
    """Stand in for the API. By default every text comes back marked "ru: "."""
    sent = {}

    def create(**request):
        sent.update(request)
        asked = json.loads(request["messages"][1]["content"])["fields"]
        text = reply if reply is not None else json.dumps(
            {"fields": [{"key": f["key"], "text": "ru: " + f["text"]} for f in asked]}
        )
        choice = SimpleNamespace(
            finish_reason=finish_reason,
            message=SimpleNamespace(content=text, refusal=refusal),
        )
        return SimpleNamespace(
            model=request["model"],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            choices=[choice],
        )

    stand_in(monkeypatch, create)
    return sent


def test_every_box_comes_back_under_its_own_key(monkeypatch):
    sent = answer_with(monkeypatch)

    result = translation.translate({"stem": "Water", "st__1__text": "A"}, "en", "ru")

    assert result == {"stem": "ru: Water", "st__1__text": "ru: A"}
    assert sent["model"] == "test-deployment"
    assert "from English into Russian" in sent["messages"][0]["content"]
    assert sent["response_format"]["json_schema"]["strict"]


@pytest.mark.parametrize("answer, reason", [
    ({"finish_reason": "content_filter"}, "refused"),
    ({"refusal": "No."}, "refused"),
    ({"finish_reason": "length"}, "too_long"),
    ({"reply": '{"fields": []}'}, "failed"),
    ({"reply": "not json"}, "failed"),
])
def test_a_reply_that_cannot_be_used_is_an_error(monkeypatch, answer, reason):
    answer_with(monkeypatch, **answer)

    with pytest.raises(llm.LLMError) as raised:
        translation.translate({"stem": "Water"}, "en", "ru")

    assert raised.value.reason == reason


@pytest.mark.parametrize("error, status, code, reason", [
    (openai.AuthenticationError, 401, None, "key"),
    (openai.RateLimitError, 429, None, "busy"),
    (openai.NotFoundError, 404, None, "failed"),
    (openai.BadRequestError, 400, "content_filter", "refused"),
    (openai.BadRequestError, 400, "unsupported_parameter", "failed"),
])
def test_an_error_from_the_service_is_named(monkeypatch, error, status, code, reason):
    def create(**request):
        response = httpx.Response(status, request=httpx.Request("POST", "https://example.invalid"))
        raise error("no", response=response, body={"code": code})

    stand_in(monkeypatch, create)

    with pytest.raises(llm.LLMError) as raised:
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


@pytest.mark.parametrize("missing", [
    "azure_openai_api_key", "azure_openai_endpoint", "azure_openai_deployment",
])
def test_unless_all_three_settings_are_there_the_button_is_off(client, db, monkeypatch, missing):
    monkeypatch.setattr(settings, missing, "")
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
