"""The load test: it must never touch a real site, and must notice a lost answer."""
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys

import httpx
import pytest

from loadtest import __main__ as tool
from loadtest.crowd import Plan
from loadtest.report import Log, as_text, summarise
from loadtest.seed import seed
from loadtest.student import Student


@pytest.mark.parametrize("label", ["", "dev", "production"])
def test_a_real_site_is_never_filled(monkeypatch, label):
    from app.config import settings

    monkeypatch.setattr(settings, "env_label", label)
    with pytest.raises(SystemExit, match="Refused"):
        seed(1, 1, 60)


@pytest.mark.parametrize("page", [
    "<body>", '<div class="env-banner" role="note">DEV · test environment',
    "<p>LOADTEST</p>",
])
def test_a_real_site_is_never_loaded(monkeypatch, page):
    monkeypatch.setattr(tool.httpx, "get", lambda *a, **k: httpx.Response(200, text=page))
    with pytest.raises(SystemExit, match="Refused"):
        tool.check_target("https://example.test")


def test_the_copy_uses_only_a_database_named_for_it():
    with pytest.raises(SystemExit, match="Refused"):
        tool.start_copy("postgresql://loadtest:x@host/nbo", 1, 1, 1, 1, None)


def student(answer):
    async def go():
        transport = httpx.MockTransport(answer)
        async with httpx.AsyncClient(transport=transport, base_url="http://x") as client:
            s = Student(1, client, Plan(1, 1, 1, 1, 0), Log())
            s.base, s.origin = "/a", 0.0
            s.answers = {"7": {"1": True, "2": False, "3": None}}
            await s.submit()
            return s

    return asyncio.run(go())


@pytest.mark.parametrize("stored, lost", [
    ({"1": True, "2": False}, 0), ({"1": True}, 1), ({"1": False, "2": False}, 1), ({}, 2),
])
def test_a_lost_answer_is_noticed(stored, lost):
    s = student(lambda request: httpx.Response(200, json={"answers": {"7": {"response": stored}}}))
    assert (s.outcome, s.lost) == ("submitted", lost)


def test_not_being_able_to_check_is_not_a_loss(monkeypatch):
    from loadtest import student as module

    monkeypatch.setattr(module, "GIVE_UP", 0.05)
    s = student(lambda request: httpx.Response(200 if request.method == "POST" else 503))
    assert (s.outcome, s.lost, s.checked) == ("submitted", 0, False)


def _part(took=0.1, problem=None, lost=0, outcome="submitted", unchecked=0):
    log = Log()
    log.request("save answer", took, problem)
    log.waited("from an answer to it being safe", took)
    return {"requests": dict(log.requests), "waits": dict(log.waits), "late": [0.0],
            "outcomes": {outcome: 1}, "lost": lost, "unchecked": unchecked}


@pytest.mark.parametrize("bad, passed", [
    ({}, True), ({"took": 1.5}, False), ({"problem": "503"}, False), ({"lost": 1}, False),
    ({"unchecked": 1}, False),
    ({"outcome": "did not submit"}, False),
])
def test_when_a_round_has_passed(bad, passed):
    result = summarise([_part(), _part(**bad)], 120, 2)
    assert result["passed"] is passed
    assert ("**PASSED**" in as_text(result, "about")) is passed


def test_a_small_round_against_a_running_site(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = {**os.environ, "NBO_DATABASE_URL": f"sqlite:///{tmp_path}/loadtest.db", "NBO_ENV_LABEL": "loadtest",
           "NBO_IMPORT_WORKERS": "0", "NBO_METRICS_WORKERS": "0"}
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "error"], env=env)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(f"{url}/healthz", timeout=2).status_code == 200:
                    break
            except httpx.HTTPError:
                asyncio.run(asyncio.sleep(0.2))
        subprocess.run([sys.executable, "-m", "loadtest", "--seed-only", "--students", "2", "--speed", "1",
                        "--questions", "3"], env=env, check=True)
        tool.check_target(url)
        plan = Plan(speed=60, exam=300, sign_in=30, rush=30, offline=1)
        parts, imitated = tool.drive(url, 120, plan, processes=1)
    finally:
        server.terminate()
        server.wait(10)
    result = summarise(parts, 120, imitated)
    assert result["outcomes"] == {"submitted": 2}
    assert result["lost_answers"] == 0 and result["requests"]["save answer"]["count"] >= 6
