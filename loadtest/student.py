"""One imitated student. Follows app/static/js/exam.js: the same requests, the same queue
that sends one answer at a time and joins what waits, the same retries.

All waiting between actions is divided by `speed`. Retries and time limits are not: they
happen in real time, as they would.
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import time

import httpx

from loadtest import PASSWORD, SLUG

DATA = re.compile(r'<script type="application/json" id="exam-data">(.*?)</script>', re.S)
AHEAD = re.compile(r'fetch\("(/survival/paper/\w+)"\)')
GIVE_UP = 180  # seconds a student keeps trying to do one thing


class Offline(Exception):
    pass


class Student:
    def __init__(self, number: int, client: httpx.AsyncClient, plan, log) -> None:
        self.name = f"load{number}"
        self.client, self.plan, self.log = client, plan, log
        self.rng = random.Random(number)
        self.cookies: dict[str, str] = {}
        self.pending: dict[str, dict] = {}
        self.clicked: dict[str, float] = {}  # question: when its oldest unsaved answer was given
        self.events: list[dict] = []
        self.seq = 0
        self.failures = 0
        self.online = True
        self.over = False
        self.wake = asyncio.Event()
        self.answers: dict[str, dict] = {}
        self.outcome = "did not get in"
        self.lost = 0
        self.checked = False

    # --- Requests ----------------------------------------------------------- #
    async def ask(self, kind: str, method: str, path: str, **kwargs) -> httpx.Response:
        if not self.online:
            raise Offline
        headers = {"Cookie": "; ".join(f"{k}={v}" for k, v in self.cookies.items())}
        began = time.perf_counter()
        try:
            response = await self.client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as error:
            self.log.request(kind, time.perf_counter() - began, type(error).__name__)
            raise
        problem = None if response.status_code < 400 else str(response.status_code)
        self.log.request(kind, time.perf_counter() - began, problem)
        for name, value in response.cookies.items():
            self.cookies[name] = value
        return response

    async def insist(self, kind: str, method: str, path: str, **kwargs) -> httpx.Response | None:
        """Like a person who presses again when a page does not open."""
        until = time.perf_counter() + GIVE_UP
        while time.perf_counter() < until:
            try:
                response = await self.ask(kind, method, path, **kwargs)
                if response.status_code < 400:
                    return response
            except (httpx.HTTPError, Offline):
                pass
            await asyncio.sleep(self.rng.uniform(1, 4))
        return None

    async def pause(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds) / self.plan.speed)

    # --- The sitting -------------------------------------------------------- #
    async def run(self) -> None:
        plan, rng = self.plan, self.rng
        await self.pause(rng.uniform(0, plan.sign_in))
        if not await self.insist("sign in", "POST", "/auth/login",
                                 data={"login": self.name, "password": PASSWORD, "next": "/survival"}):
            return
        waiting = await self.insist("other page", "GET", f"/survival/{SLUG}")
        # The browser keeps the locked paper, so it is fetched once: while waiting.
        kept = AHEAD.search(waiting.text) if waiting is not None else None
        if kept:
            await self.pause(rng.uniform(0, 60))
            await self.insist("paper file", "GET", kept.group(1))
        await asyncio.sleep(max(0.0, plan.starts_at - time.perf_counter()))
        await self.pause(rng.uniform(0, plan.rush))

        began = time.perf_counter()
        started = await self.insist("start", "POST", f"/survival/{SLUG}/start")
        if started is None or "/attempt/" not in started.headers.get("location", ""):
            return
        self.base = started.headers["location"]
        page = await self.insist("exam page", "GET", self.base)
        if page is None:
            return
        data = json.loads(DATA.search(page.text).group(1))
        if not kept or kept.group(1) != data["file"]:
            await self.insist("paper file", "GET", data["file"] or data["plain"])
        self.log.waited("from pressing Start to seeing the exam", time.perf_counter() - began)
        self.origin = time.perf_counter()
        questions = [(str(q["eq"]), [str(s) for s in q["statements"]]) for q in data["order"]]
        if not questions or not all(ids for _, ids in questions):
            self.outcome = "could not read the exam page"
            return
        self.outcome = "did not submit"

        helpers = [asyncio.create_task(c) for c in (
            self.saver(), self.every(10, self.send_events), self.every(30, self.check_clock),
            self.every(15, self.activity), self.connection())]
        try:
            await self.work(questions)
        finally:
            self.over = True
            for helper in helpers:
                helper.cancel()
            await asyncio.gather(*helpers, return_exceptions=True)
        self.online = True
        await self.submit()

    async def work(self, questions) -> None:
        share = self.plan.exam * self.rng.uniform(0.8, 0.98) / len(questions)
        for eq, statements in questions:
            self.event("question_shown", eq)
            beats = [self.rng.uniform(0.5, 1.5) for _ in range(len(statements) + 1)]
            step = share / sum(beats)
            for beat, statement in zip(beats, statements):
                await self.pause(beat * step)
                value = self.rng.random() < 0.5
                self.answers.setdefault(eq, dict.fromkeys(statements))[statement] = value
                self.event("statement_answered", eq, statement, {"value": value})
                self.queue(eq)
            await self.pause(beats[-1] * step)
            self.event("question_left", eq, None, {"ms": 1000})
            self.queue(eq, changed=False)

    async def submit(self) -> None:
        payload = json.dumps({"answers": list(self.pending.values()), "events": self.events[-500:]})
        began = time.perf_counter()
        done = await self.insist("submit", "POST", f"{self.base}/submit", data={"payload": payload})
        if done is None:
            return
        self.log.waited("from pressing Submit to the next page", time.perf_counter() - began)
        self.outcome = "submitted"
        # What does the server have? Every answer the student gave has to be there.
        state = await self.insist("other page", "GET", f"{self.base}/state")
        if state is None:
            return  # nobody knows; that is not the same as lost
        self.checked = True
        stored = state.json()["answers"]
        for eq, given in self.answers.items():
            response = (stored.get(eq) or {}).get("response") or {}
            self.lost += sum(response.get(s) is not v for s, v in given.items() if v is not None)

    # --- Answers: one at a time, the newest state of each question ---------- #
    def queue(self, eq: str, changed: bool = True) -> None:
        self.pending[eq] = {
            "exam_question_id": int(eq), "response": dict(self.answers[eq]),
            "seconds_spent": int(time.perf_counter() - self.origin), "flagged": False}
        if changed:
            self.clicked.setdefault(eq, time.perf_counter())
        self.wake.set()

    async def saver(self) -> None:
        while True:
            await self.wake.wait()
            if not self.pending:
                self.wake.clear()
                continue
            eq, payload = next(iter(self.pending.items()))
            clicked = self.clicked.pop(eq, None)
            try:
                response = await self.ask("save answer", "POST", f"{self.base}/answer", json=payload)
                if response.status_code >= 400:
                    raise httpx.HTTPError(str(response.status_code))
                self.failures = 0
                if self.pending.get(eq) is payload:
                    del self.pending[eq]
                if clicked is not None:
                    self.log.waited("from an answer to it being safe", time.perf_counter() - clicked)
            except (httpx.HTTPError, Offline):
                if clicked is not None:
                    self.clicked[eq] = min(clicked, self.clicked.get(eq, clicked))
                self.failures += 1
                await asyncio.sleep(min(15.0, 0.4 * 2 ** min(self.failures, 5)))

    # --- Everything else the page does by itself ----------------------------- #
    def event(self, kind: str, eq: str | None, statement: str | None = None, data=None) -> None:
        self.events.append({
            "p": "loadtest", "n": self.seq, "k": kind,
            "ms": int((time.perf_counter() - self.origin) * 1000),
            "q": int(eq) if eq else None, "s": int(statement) if statement else None, "d": data or {}})
        self.seq += 1

    async def every(self, seconds: float, action) -> None:
        await self.pause(self.rng.uniform(0, seconds))
        while True:
            try:
                await action()
            except (httpx.HTTPError, Offline):
                pass
            await self.pause(seconds)

    async def send_events(self) -> None:
        batch = self.events[:100]
        if batch:
            response = await self.ask("send events", "POST", f"{self.base}/events", json={"events": batch})
            if response.status_code < 400:
                self.events = self.events[len(batch):]

    async def check_clock(self) -> None:
        await self.ask("check clock", "GET", f"{self.base}/state")

    async def activity(self) -> None:
        self.event("activity", None, None, {"pointer": 40, "scroll": 5})

    async def connection(self) -> None:
        """Some students lose their connection once, for one to five minutes."""
        if self.rng.random() >= self.plan.offline:
            return
        await self.pause(self.rng.uniform(0.1, 0.8) * self.plan.exam)
        self.online = False
        await self.pause(self.rng.uniform(60, 300))
        self.online = True
