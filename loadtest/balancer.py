"""A tiny load balancer for the load test, so that several copies of the site can be tried on one
machine: `python -m loadtest --copies 4`. Not for anything real.

It passes on connections, not requests: each new connection goes to the next copy that answers.
When a copy dies, its connections break, as a student's connection would.
"""
from __future__ import annotations

import asyncio
import sys
import time

REST = 1.0  # seconds a copy that did not answer is left alone


class Balancer:
    def __init__(self, ports: list[int]) -> None:
        self.ports, self.turn = ports, 0
        self.asleep: dict[int, float] = {}

    async def _open(self):
        """A connection to the next copy that takes one."""
        for only_awake in (True, False):
            for _ in self.ports:
                port = self.ports[self.turn % len(self.ports)]
                self.turn += 1
                if only_awake and self.asleep.get(port, 0) > time.monotonic():
                    continue
                try:
                    return await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    self.asleep[port] = time.monotonic() + REST
        return None

    async def serve(self, reader, writer) -> None:
        behind = await self._open()
        if behind is None:
            writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            writer.close()
            return
        await asyncio.gather(self._pass_on(reader, behind[1]), self._pass_on(behind[0], writer))

    @staticmethod
    async def _pass_on(source, target) -> None:
        try:
            while data := await source.read(65536):
                target.write(data)
                await target.drain()
        except OSError:
            pass
        finally:
            target.close()


async def run(port: int, ports: list[int]) -> None:
    server = await asyncio.start_server(Balancer(ports).serve, "127.0.0.1", port, backlog=2048)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(run(int(sys.argv[1]), [int(p) for p in sys.argv[2:]]))
