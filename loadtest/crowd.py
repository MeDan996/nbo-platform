"""Many students in one process."""
from __future__ import annotations

import asyncio
import time
from collections import Counter
from dataclasses import dataclass
from http.cookiejar import DefaultCookiePolicy

import httpx

from loadtest.report import Log
from loadtest.student import Student


@dataclass
class Plan:
    """Times are in seconds of the imitated exam."""

    speed: float
    exam: float
    sign_in: float
    rush: float
    offline: float
    starts_at: float = 0.0


class _NoCookies(DefaultCookiePolicy):
    def set_ok(self, cookie, request) -> bool:
        return False


async def _crowd(url: str, numbers: range, plan: Plan, warm_up: float) -> dict:
    log = Log()
    plan.starts_at = time.perf_counter() + warm_up + plan.sign_in / plan.speed

    async def watch() -> None:
        while True:
            due = time.perf_counter() + 0.2
            await asyncio.sleep(0.2)
            log.late.append(time.perf_counter() - due)

    limits = httpx.Limits(max_connections=2000, max_keepalive_connections=2000,
                          keepalive_expiry=3)  # the server closes idle ones after 5 s
    # Cookies are kept by each student, not by the shared client.
    async with httpx.AsyncClient(base_url=url, timeout=60, limits=limits, follow_redirects=False) as client:
        client.cookies.jar.set_policy(_NoCookies())
        watcher = asyncio.create_task(watch())
        students = [Student(n, client, plan, log) for n in numbers]
        ends = await asyncio.gather(*(s.run() for s in students), return_exceptions=True)
        watcher.cancel()
    outcomes = Counter(
        f"broke: {end!r}"[:120] if isinstance(end, Exception) else s.outcome
        for s, end in zip(students, ends)
    )
    return {"requests": dict(log.requests), "waits": dict(log.waits), "late": log.late,
            "outcomes": outcomes, "lost": sum(s.lost for s in students),
            "unchecked": sum(s.outcome == "submitted" and not s.checked for s in students)}


def run_crowd(args) -> dict:
    return asyncio.run(_crowd(*args))


