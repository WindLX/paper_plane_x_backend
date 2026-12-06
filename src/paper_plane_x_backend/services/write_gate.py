"""Single-event-loop gate for a consistent application-data snapshot."""

import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager


class WriteGate:
    def __init__(self) -> None:
        self._writers = 0
        self._snapshot: asyncio.Event | None = None

    @contextmanager
    def try_write(self) -> Generator[bool]:
        if self._snapshot is not None:
            yield False
            return
        self._writers += 1
        try:
            yield True
        finally:
            self._writers -= 1

    @asynccontextmanager
    async def write(self) -> AsyncGenerator[None]:
        # Background workers may wait; interactive mutations instead return 409.
        while (snapshot := self._snapshot) is not None:
            await snapshot.wait()
        with self.try_write():
            yield

    def begin_snapshot(self) -> bool:
        if self._writers or self._snapshot is not None:
            return False
        self._snapshot = asyncio.Event()
        return True

    def end_snapshot(self) -> None:
        snapshot = self._snapshot
        assert snapshot is not None
        self._snapshot = None
        snapshot.set()


write_gate = WriteGate()
