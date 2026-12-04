"""Provider cancellation hygiene (BUG-TTS-009).

A cancelled TTS synthesis (session end, shutdown) used to leave the `piper`
child process running until it finished on its own. The subprocess lifetime must
be tied to the awaiting task.
"""

from __future__ import annotations

import asyncio

import pytest

from bayaan_server.providers import piper


class _FakeProcess:
    def __init__(self) -> None:
        self.killed = False
        self.waited = False
        self.returncode = None
        self._block = asyncio.Event()

    async def communicate(self, _data: bytes):
        await self._block.wait()  # never completes on its own
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self):
        self.waited = True
        return self.returncode


def test_cancelling_piper_kills_and_reaps_the_child(monkeypatch) -> None:
    proc = _FakeProcess()

    async def fake_exec(*_args, **_kwargs):
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)

    async def run() -> None:
        task = asyncio.create_task(
            piper._run_piper("piper", ["--model", "voice.onnx"], "نص")
        )
        await asyncio.sleep(0.01)  # let it reach communicate()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert proc.killed is True, "a cancelled synthesis must kill the child"
    assert proc.waited is True, "the child must be reaped, not left a zombie"
