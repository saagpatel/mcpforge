"""Stand-ins for the programs that validation starts."""

import subprocess
from unittest.mock import MagicMock


class FakeProcess:
    def __init__(self, stdout=b"", stderr=b"", returncode=0, *, timeout=False) -> None:
        self.stdout, self.stderr = stdout, stderr
        self.returncode = None if timeout else returncode
        self.kill = MagicMock()

    def poll(self) -> int | None:
        if self.returncode is None and not self.kill.called:
            raise TimeoutError  # in place of the time that would pass
        return -9 if self.returncode is None else self.returncode


def started(*processes: FakeProcess):
    """A side effect for mcpforge.sandbox.Popen: one process after the other."""
    waiting = list(processes)

    def start(_: list[str], *, stdout, stderr, **__: object) -> FakeProcess:
        process = waiting.pop(0)
        stdout.write(process.stdout)
        (stdout if stderr == subprocess.STDOUT else stderr).write(process.stderr)
        return process

    return start


def end_fake(process: FakeProcess, own_group: bool) -> None:
    """In place of the real clean-up, which must never see a made-up process number."""
    process.kill()
