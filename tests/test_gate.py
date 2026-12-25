"""Only as many requests at a time as there are database connections."""
from __future__ import annotations

import asyncio

import httpx

from app.gate import Gate


class App:
    def __init__(self):
        self.inside = self.most = 0

    async def __call__(self, scope, receive, send):
        body = b""
        while scope["method"] == "POST":
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        self.inside += 1
        self.most = max(self.most, self.inside)
        try:
            await asyncio.sleep(0.02)
            if scope["path"] == "/broken":
                raise ValueError
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": body})
        finally:
            self.inside -= 1


def ask(gate, *requests):
    async def go():
        transport = httpx.ASGITransport(app=gate, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            return await asyncio.gather(*(client.request(*r[:2], content=r[2] if r[2:] else None) for r in requests))

    return asyncio.run(go())


def test_the_rest_wait_for_their_turn():
    app = App()
    answers = ask(Gate(app, slots=3), *[("GET", "/")] * 20)
    assert {a.status_code for a in answers} == {200}
    assert app.most == 3


def test_what_was_sent_arrives_whole():
    big = b"x" * 3_000_000  # more than is read before taking a place
    small, large = ask(Gate(App(), slots=1), ("POST", "/", b"hello"), ("POST", "/", big))
    assert small.content == b"hello" and large.content == big


def test_a_request_that_breaks_gives_its_place_back():
    ask(Gate(App(), slots=1), *[("GET", "/broken")] * 3, ("GET", "/"))[-1].raise_for_status()


def test_nobody_waits_for_ever_and_static_files_do_not_wait():
    app = App()
    answers = ask(Gate(app, slots=1, patience=0.01), *[("GET", "/")] * 5, ("GET", "/static/a.css"))
    codes = [a.status_code for a in answers]
    assert codes[-1] == 200 and codes.count(503) == 4
    assert answers[codes.index(503)].headers["retry-after"] == "5"
