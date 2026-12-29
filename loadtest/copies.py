"""The copy, or the several copies, of the site that `python -m loadtest --database` starts here."""
from __future__ import annotations

import signal
import subprocess
import sys
import threading
import time

import httpx

AGAIN = 10  # seconds until a copy that was stopped is started again


def answers(port: int) -> bool:
    try:
        return httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=5).status_code == 200
    except httpx.HTTPError:
        return False


def end(process) -> None:
    process.terminate()
    try:
        process.wait(15)
    except subprocess.TimeoutExpired:
        process.kill()  # too busy to stop politely
        process.wait()


class Site:
    """`copies` = 1: one service with `workers` processes, as `role=all`.
    More: so many `role=web` behind a balancer, and one `role=worker`."""

    def __init__(self, env: dict, port: int, workers: int = 1, copies: int = 1) -> None:
        self.env, self.port, self.copies = env, port, copies
        self.told: list[str] = []
        self.running: dict[int, subprocess.Popen] = {}
        self.balancer = None
        self.over = threading.Event()
        self.troublemaker = None
        try:
            if copies == 1:
                self._start(port, "--workers", str(workers))
                self._wait([port])
                return
            ports = [port + 1 + n for n in range(copies + 1)]
            for each in ports:  # all at the same moment, as a host does
                self._start(each)
            self.balancer = subprocess.Popen(
                [sys.executable, "-m", "loadtest.balancer", str(port), *map(str, ports[1:])])
            self._wait([*ports, port])
        except BaseException:
            self.stop()
            raise

    def _start(self, port: int, *more: str) -> None:
        env = self.env
        if self.copies > 1:
            env = {**env, "NBO_ROLE": "worker" if port == self.port + 1 else "web", "NBO_COPIES": str(self.copies)}
        self.running[port] = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning",
             "--no-access-log", *more], env=env)

    def _wait(self, ports: list[int]) -> None:
        for port in ports:
            for _ in range(120):
                if port in self.running and self.running[port].poll() is not None:
                    raise SystemExit("The copy of the site did not start.")
                if answers(port):
                    break
                time.sleep(0.5)
            else:
                raise SystemExit("The copy of the site did not start.")

    def make_trouble(self, seconds: float) -> None:
        """In the middle of a round of `seconds`: tell one copy to stop, and later kill another.
        Each is started again, as a host would."""
        def run() -> None:
            for share, port, how in ((0.4, self.port + 2, signal.SIGTERM), (0.6, self.port + 3, signal.SIGKILL)):
                if self.over.wait(max(0.0, began + seconds * share - time.monotonic())):
                    return
                old = self.running[port]
                asked = time.monotonic()
                old.send_signal(how)
                try:
                    old.wait(60)
                except subprocess.TimeoutExpired:
                    old.kill()
                    old.wait()
                    self.told.append("a copy did not stop within 60 s")
                self.told.append(f"{how.name} to one copy, gone after {time.monotonic() - asked:.1f} s")
                if self.over.wait(AGAIN):
                    return
                self._start(port)

        began = time.monotonic()
        self.troublemaker = threading.Thread(target=run, daemon=True)
        self.troublemaker.start()

    def stop(self) -> None:
        self.over.set()
        if self.troublemaker is not None:
            self.troublemaker.join()
        for process in [*self.running.values(), *([self.balancer] if self.balancer else [])]:
            if process.poll() is None:
                process.terminate()
        for process in [*self.running.values(), *([self.balancer] if self.balancer else [])]:
            end(process)
