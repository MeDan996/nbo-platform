"""Lets in only as many requests at a time as there are database connections.

FastAPI runs a request in several steps, each on a thread from one pool: it opens the
database session in one step, runs the page in the next and closes the session in a third.
Without a gate, about 40 requests at once stopped the whole site for 30 seconds: every thread
waited for a connection, and the requests that had the connections waited for a thread.

Here a request waits for its turn before it takes either. Waiting costs almost nothing.

It also notes when a request had arrived (`arrived`): an answer that reached the site before the
end of the time counts, however long it had to wait in here.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime

from starlette.responses import PlainTextResponse

from app.db import utcnow
from app.services import presence

BODY_LIMIT = 1024 * 1024
# Checking a password takes 64 MB and 60 ms of a processor, on purpose. Thirty at once would need
# 2 GB, and would keep all places from students who are writing.
PASSWORD_PATHS = ("/auth/login", "/auth/register")
PASSWORDS_AT_ONCE = 6
BUSY = "Сайт перегружен, обновите страницу. · Сайт ашыкча жүктөлгөн, баракты жаңыртыңыз. · The site is busy, please reload."


def arrived(request) -> datetime:
    """When the whole request had reached the site, by the clock of the server."""
    return request.scope.get("nbo_arrived") or utcnow()


class Gate:
    def __init__(self, app, slots: int, patience: float = 25.0) -> None:
        self.app, self.patience = app, patience
        self.slots = asyncio.Semaphore(slots)
        self.passwords = asyncio.Semaphore(min(PASSWORDS_AT_ONCE, slots))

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

        scope["nbo_arrived"] = utcnow()
        began, status = time.perf_counter(), 0
        password = scope["method"] == "POST" and scope["path"].startswith(PASSWORD_PATHS)

        async def send_and_note(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            if password:
                await asyncio.wait_for(self.passwords.acquire(), self.patience)
            try:
                await asyncio.wait_for(self.slots.acquire(), self.patience)
            except BaseException:
                if password:
                    self.passwords.release()
                raise
        except TimeoutError:
            presence.count(scope["path"], 503, time.perf_counter() - began)
            # Better an honest answer now than one nobody waits for. The exam page tries again.
            await self._busy(scope, receive_again, send)
            return
        try:
            await self.app(scope, receive_again, send_and_note)
        finally:
            self.slots.release()
            if password:
                self.passwords.release()
            presence.count(scope["path"], status, time.perf_counter() - began)

    async def _busy(self, scope, receive, send) -> None:
        busy = PlainTextResponse(BUSY, status_code=503, headers={"Retry-After": "5"})
        await busy(scope, receive, send)
