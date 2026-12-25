"""python -m loadtest --students 20000 --database postgresql://...   (see docs/LOADTEST.md)"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from loadtest import LABEL
from loadtest.crowd import Plan, run_crowd


def check_target(url: str) -> None:
    """Only a site that says it is a load test site may be loaded."""
    try:
        page = httpx.get(f"{url}/auth/login", timeout=30, follow_redirects=False).text
    except httpx.HTTPError as error:
        raise SystemExit(f"No answer from {url}: {error!r}")
    if f'<div class="env-banner" role="note">{LABEL.upper()} ' not in page:
        raise SystemExit(f"Refused: {url} is not a load test site (NBO_ENV_LABEL is not '{LABEL}').")


def drive(url: str, students: int, plan: Plan, processes: int) -> tuple[list[dict], int]:
    imitated = max(1, round(students / plan.speed))
    processes = min(processes, imitated)
    step = -(-imitated // processes)
    parts = [range(at, min(imitated, at + step)) for at in range(0, imitated, step)]
    if len(parts) == 1:
        return [run_crowd((url, parts[0], plan, 1.0))], imitated
    with multiprocessing.get_context("spawn").Pool(len(parts)) as pool:
        return pool.map(run_crowd, [(url, part, plan, 3.0) for part in parts]), imitated


def start_copy(database: str, port: int, workers: int, speed_minutes: int, imitated: int, args):
    """A copy of the site on this machine, with an empty database that is named for it."""
    if LABEL not in urlsplit(database).path:
        raise SystemExit(f"Refused: the name of the database must contain '{LABEL}'.")
    env = {**os.environ, "NBO_DATABASE_URL": database, "NBO_ENV_LABEL": LABEL, "NBO_IMPORT_WORKERS": "0",
           "NBO_DEBUG": "false", "NBO_BOOTSTRAP_ADMIN_EMAIL": "", "NBO_BOOTSTRAP_ADMIN_PASSWORD": ""}
    url = f"http://127.0.0.1:{port}"
    # One process makes the tables. Several would all try to, at the same moment (issue 67).
    server = _serve(env, port, 1)
    seeding = subprocess.run(
        [sys.executable, "-m", "loadtest", "--seed-only", "--students", str(imitated), "--speed", "1",
         "--questions", str(args.questions), "--real-minutes", str(speed_minutes),
         "--finished", str(args.finished)], env=env)
    if seeding.returncode or workers > 1:
        _stop(server)
    if seeding.returncode:
        raise SystemExit(seeding.returncode)
    return (server if workers == 1 else _serve(env, port, workers)), url


def _serve(env: dict, port: int, workers: int):
    server = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning",
         "--workers", str(workers), "--no-access-log"], env=env)
    for _ in range(120):
        time.sleep(0.5)
        if server.poll() is not None:
            break
        try:
            if httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=5).status_code == 200:
                return server
        except httpx.HTTPError:
            continue
    _stop(server)
    raise SystemExit("The copy of the site did not start.")


def _stop(server) -> None:
    server.terminate()
    try:
        server.wait(15)
    except subprocess.TimeoutExpired:
        server.kill()  # too busy to stop politely


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m loadtest", description=__doc__)
    p.add_argument("--students", type=int, default=20_000, help="students to imitate the load of")
    p.add_argument("--speed", type=float, default=60, help="how much faster than life; 1 imitates every student")
    p.add_argument("--exam-minutes", type=float, default=180)
    p.add_argument("--questions", type=int, default=50)
    p.add_argument("--sign-in-minutes", type=float, default=30, help="students sign in over this time")
    p.add_argument("--rush-minutes", type=float, default=5, help="and press Start within this time")
    p.add_argument("--offline", type=float, default=0.1, help="share of students who lose their connection")
    p.add_argument("--finished", type=int, default=0, help="sittings that are over before the test")
    p.add_argument("--processes", type=int, default=2, help="processes that imitate students")
    p.add_argument("--database", help="empty Postgres database: starts a copy of the site here")
    p.add_argument("--workers", type=int, default=1, help="processes of that copy")
    p.add_argument("--port", type=int, default=8199)
    p.add_argument("--url", help="a load test site that is already running and seeded")
    p.add_argument("--save", help="write the report to this file, and the numbers beside it as .json")
    p.add_argument("--note", default="", help="a line for the report: machine, version")
    p.add_argument("--seed-only", action="store_true", help="fill the database of NBO_DATABASE_URL and stop")
    p.add_argument("--real-minutes", type=int, help=argparse.SUPPRESS)
    args = p.parse_args()
    if args.speed <= 0 or args.students < 1:
        p.error("speed and students must be positive")

    imitated = max(1, round(args.students / args.speed))
    # The deadline is real time. Slow answers must not run into it.
    real_minutes = args.real_minutes or int(args.exam_minutes / args.speed * 2 + 30)
    if args.seed_only:
        from loadtest.seed import seed

        seed(imitated, args.questions, real_minutes, args.finished)
        return
    if bool(args.database) == bool(args.url):
        p.error("give either --database or --url")

    from loadtest.report import as_text, summarise

    plan = Plan(speed=args.speed, exam=args.exam_minutes * 60, sign_in=args.sign_in_minutes * 60,
                rush=args.rush_minutes * 60, offline=args.offline)
    server, url = None, (args.url or "").rstrip("/")
    try:
        if args.database:
            server, url = start_copy(args.database, args.port, args.workers, real_minutes, imitated, args)
        check_target(url)
        took = (args.sign_in_minutes + args.rush_minutes + args.exam_minutes) / args.speed
        print(f"{imitated} imitated students, about {took:.1f} minutes...", flush=True)
        parts, imitated = drive(url, args.students, plan, args.processes)
    finally:
        if server is not None:
            _stop(server)

    result = summarise(parts, args.students, imitated)
    about = (f"{args.exam_minutes:g}-minute exam of {args.questions} questions, imitated {args.speed:g} times faster "
             f"by {imitated:,} students; all start within {args.rush_minutes:g} minutes; {args.offline:.0%} lose their "
             f"connection for a while; {args.finished:,} sittings already finished.")
    if args.database:
        about += f" The site: {args.workers} process(es) on the machine of the test ({os.cpu_count()} cores)."
    if args.note:
        about += " " + args.note
    text = as_text(result, about)
    print("\n" + text)
    if args.save:
        path = Path(args.save)
        path.write_text(text)
        path.with_suffix(".json").write_text(json.dumps({"about": about, **result}, indent=1) + "\n")


if __name__ == "__main__":
    main()
