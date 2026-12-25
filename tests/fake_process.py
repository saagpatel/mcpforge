"""Stand-ins for the programs that validation starts."""

import asyncio
from unittest.mock import MagicMock


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, *, timeout=False) -> None:
        self.stdout, self.stderr, self.returncode = stdout, stderr, returncode
        self.timeout = timeout
        self.kill = MagicMock()

    async def wait(self) -> int:
        if self.timeout and not self.kill.called:
            raise TimeoutError
        return self.returncode


def started(*processes: FakeProcess):
    """A side effect for asyncio.create_subprocess_exec: one process after the other."""
    waiting = list(processes)

    def start(*_: str, stdout, stderr, **__: object) -> FakeProcess:
        process = waiting.pop(0)
        stdout.write(process.stdout)
        (stdout if stderr == asyncio.subprocess.STDOUT else stderr).write(process.stderr)
        return process

    return start


def end_fake(process: FakeProcess, own_group: bool) -> None:
    """In place of the real clean-up, which must never see a made-up process number."""
    if process.timeout:
        process.kill()
