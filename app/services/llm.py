"""Calls to the language model, a deployment in Azure OpenAI.

Every feature that needs a model goes through `ask_json`, so the address, the
key and the handling of failures live in one place.
"""
from __future__ import annotations

import json
import logging

import openai

from app.config import settings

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


def ask_json(task: str, system: str, user: str, schema: dict, max_tokens: int = 32_000) -> dict:
    """Send one request and return the reply, which follows `schema`.

    `task` names the request in the logs and in the schema.
    """
    try:
        completion = _client().chat.completions.create(
            model=settings.azure_openai_deployment,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {"name": task, "strict": True, "schema": schema},
            },
            max_completion_tokens=max_tokens,
        )
    except (openai.AuthenticationError, openai.PermissionDeniedError) as exc:
        log.error("%s: the API key was rejected: %s", task, exc)
        raise LLMError("key") from exc
    except openai.RateLimitError as exc:
        log.warning("%s: rate limited: %s", task, exc)
        raise LLMError("busy") from exc
    except openai.BadRequestError as exc:
        log.error("%s: request rejected: %s", task, exc)
        # Azure's content filter turns down the prompt itself with this code.
        raise LLMError("refused" if exc.code == "content_filter" else "failed") from exc
    except openai.APIError as exc:
        # Includes a wrong endpoint or deployment name; the log says which.
        log.error("%s failed: %s", task, exc)
        raise LLMError("failed") from exc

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
