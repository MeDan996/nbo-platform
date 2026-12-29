"""Lets in only as many requests at a time as there are database connections.

FastAPI runs a request in several steps, each on a thread from one pool: it opens the
database session in one step, runs the page in the next and closes the session in a third.
Without a gate, about 40 requests at once stopped the whole site for 30 seconds: every thread
waited for a connection, and the requests that had the connections waited for a thread.

Here a request waits for its turn before it takes either. Waiting costs almost nothing.
"""
from __future__ import annotations

import asyncio
import time

from starlette.responses import PlainTextResponse

from app.services import presence

BODY_LIMIT = 1024 * 1024
BUSY = "Сайт перегружен, обновите страницу. · Сайт ашыкча жүктөлгөн, баракты жаңыртыңыз. · The site is busy, please reload."


class Gate:
    def __init__(self, app, slots: int, patience: float = 25.0) -> None:
        self.app, self.patience = app, patience
        self.slots = asyncio.Semaphore(slots)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["path"].startswith("/static/"):
            await self.app(scope, receive, send)
            return

        # The exam page marks a request that carries no answer. When all places are taken it is
        # turned away at once, so that it does not stand in the way of answers.
        if self.slots.locked() and (b"x-nbo-can-wait", b"1") in scope["headers"]:
            await self._busy(scope, receive, send)
            return

        # A slow phone sends its request before it takes a place, not while holding one.
        early = []
        if scope["method"] not in ("GET", "HEAD"):
            size = 0
            while size <= BODY_LIMIT:
                message = await receive()
                early.append(message)
                size += len(message.get("body", b""))
                if message["type"] != "http.request" or not message.get("more_body"):
                    break

        async def receive_again():
            return early.pop(0) if early else await receive()

        began, status = time.perf_counter(), 0

        async def send_and_note(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await asyncio.wait_for(self.slots.acquire(), self.patience)
        except TimeoutError:
            presence.count(scope["path"], 503, time.perf_counter() - began)
            # Better an honest answer now than one nobody waits for. The exam page tries again.
            await self._busy(scope, receive_again, send)
            return
        try:
            await self.app(scope, receive_again, send_and_note)
        finally:
            self.slots.release()
            presence.count(scope["path"], status, time.perf_counter() - began)

    async def _busy(self, scope, receive, send) -> None:
        busy = PlainTextResponse(BUSY, status_code=503, headers={"Retry-After": "5"})
        await busy(scope, receive, send)
