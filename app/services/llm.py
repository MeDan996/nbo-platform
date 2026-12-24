"""Calls to the models deployed in Azure: one for text, one for images.

Every feature that needs a model goes through `ask_json` or `edit_image`, so the
addresses, the keys and the handling of failures live in one place.
"""
from __future__ import annotations

import base64
import json
import logging
from contextlib import contextmanager

import openai
from azure.core.exceptions import ClientAuthenticationError

from app.config import ImageModel, settings

log = logging.getLogger("nbo")


class LLMError(Exception):
    """`reason` is one of: key, busy, failed, refused, too_long."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def is_configured() -> bool:
    return bool(
        settings.azure_openai_api_key
        and settings.azure_openai_endpoint
        and settings.azure_openai_deployment
    )


def _client() -> openai.OpenAI:
    return openai.OpenAI(
        base_url=settings.azure_openai_endpoint,
        api_key=settings.azure_openai_api_key,
        timeout=180.0,
        max_retries=1,
    )


@contextmanager
def _named_errors(task: str):
    """Turn whatever goes wrong in a call into an `LLMError`, and log the detail."""
    try:
        yield
    except (openai.AuthenticationError, openai.PermissionDeniedError,
            ClientAuthenticationError) as exc:
        log.error("%s: sign-in was rejected: %s", task, exc)
        raise LLMError("key") from exc
    except openai.RateLimitError as exc:
        log.warning("%s: rate limited: %s", task, exc)
        raise LLMError("busy") from exc
    except openai.BadRequestError as exc:
        log.error("%s: request rejected: %s", task, exc)
        # Azure's content filters turn down the prompt itself with these codes.
        refused = exc.code in ("content_filter", "content_policy_violation", "moderation_blocked")
        raise LLMError("refused" if refused else "failed") from exc
    except openai.APIError as exc:
        # Includes a wrong endpoint or deployment name; the log says which.
        log.error("%s failed: %s", task, exc)
        raise LLMError("failed") from exc


def ask_json(
    task: str,
    system: str,
    user: str,
    schema: dict,
    max_tokens: int = 32_000,
    image: tuple[bytes, str] | None = None,
    images: list[tuple[str, bytes]] | None = None,
    timeout: float | None = None,
) -> dict:
    """Send one request and return the reply, which follows `schema`.

    `task` names the request in the logs and in the schema. `image` is a picture
    the model reads along with `user`, as its bytes and MIME type. `images` are
    several PNG pictures, each with the caption that says what it is.
    `timeout` is for work done in the background: it allows a longer wait, in
    seconds, and leaves trying again to the caller.
    """
    content: str | list = user
    if image:
        data, mime = image
        url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
        content = [
            {"type": "text", "text": user},
            {"type": "image_url", "image_url": {"url": url}},
        ]
    elif images:
        content = [{"type": "text", "text": user}]
        for caption, data in images:
            url = f"data:image/png;base64,{base64.b64encode(data).decode()}"
            content.append({"type": "text", "text": caption})
            content.append({"type": "image_url", "image_url": {"url": url, "detail": "high"}})
    client = _client()
    if timeout:
        client = client.with_options(timeout=timeout, max_retries=0)
    with _named_errors(task):
        completion = client.chat.completions.create(
            model=settings.azure_openai_deployment,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": task, "strict": True, "schema": schema},
            },
            max_completion_tokens=max_tokens,
        )

    usage = completion.usage
    log.info(
        "%s: model=%s input_tokens=%s output_tokens=%s",
        task, completion.model,
        usage and usage.prompt_tokens, usage and usage.completion_tokens,
    )
    if not completion.choices:
        raise LLMError("failed")
    choice = completion.choices[0]
    if choice.finish_reason == "content_filter" or choice.message.refusal:
        raise LLMError("refused")
    if choice.finish_reason == "length":
        raise LLMError("too_long")
    try:
        return json.loads(choice.message.content)
    except (TypeError, ValueError) as exc:
        log.error("%s: the reply is not JSON: %r", task, exc)
        raise LLMError("failed") from exc


def image_models() -> list[ImageModel]:
    """The image models an author can choose from; the first is the usual one."""
    first = []
    if settings.azure_image_endpoint and settings.azure_image_deployment:
        first = [ImageModel(settings.azure_image_name or settings.azure_image_deployment,
                            settings.azure_image_endpoint, settings.azure_image_deployment,
                            settings.azure_image_api_key)]
    return first + settings.more_image_models


def images_configured() -> bool:
    return bool(image_models())


def _image_client(model: ImageModel) -> openai.OpenAI:
    key = model.api_key
    if not key:
        from azure.identity import DefaultAzureCredential, get_bearer_token_provider

        key = get_bearer_token_provider(DefaultAzureCredential(), "https://ai.azure.com/.default")
    # An image takes minutes and costs more than text, so it is never retried unasked.
    return openai.OpenAI(
        base_url=model.endpoint, api_key=key, timeout=240.0, max_retries=0
    )


def edit_image(
    prompt: str, image: bytes, mime: str, model: ImageModel, sketch: bytes | None = None
) -> bytes:
    """Return a PNG made by `model` from `image` as `prompt` asks.

    `sketch` is a PNG that goes along as the second image. (The API also has a
    `markup` field for drawings over a picture, but only for some models.)
    """
    figure = ("figure." + mime.split("/")[1], image, mime)
    with _named_errors("image edit"):
        result = _image_client(model).images.edit(
            model=model.deployment,
            image=[figure, ("sketch.png", sketch, "image/png")] if sketch else figure,
            prompt=prompt,
            n=1,
            size="auto",
        )

    log.info("image edit: model=%s usage=%s", model.deployment, result.usage)
    try:
        return base64.b64decode(result.data[0].b64_json, validate=True)
    except (IndexError, TypeError, ValueError) as exc:
        log.error("image edit: the reply holds no image: %r", exc)
        raise LLMError("failed") from exc
