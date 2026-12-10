import asyncio
from unittest import IsolatedAsyncioTestCase

import pytest

from scrapy_playwright._loop import _ThreadedLoopAdapter


class TestThreadedLoopAdapter(IsolatedAsyncioTestCase):
    @pytest.fixture(autouse=True)
    def fresh_adapter(self, monkeypatch):
        # on Windows, the other tests share a loop that must keep running
        monkeypatch.setattr(_ThreadedLoopAdapter, "_loop", None, raising=False)
        monkeypatch.setattr(_ThreadedLoopAdapter, "_thread", None, raising=False)
        monkeypatch.setattr(_ThreadedLoopAdapter, "_coro_queue", asyncio.Queue())
        monkeypatch.setattr(_ThreadedLoopAdapter, "_stop_events", {})
        yield
        loop = _ThreadedLoopAdapter._loop
        if _ThreadedLoopAdapter._thread.is_alive():  # the test failed before stopping it
            loop.call_soon_threadsafe(loop.stop)
            _ThreadedLoopAdapter._thread.join()
        # stopping leaves the queue consumer pending, cancel it before closing the loop
        tasks = asyncio.all_tasks(loop)
        for task in tasks:
            task.cancel()
        loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
        loop.close()

    async def test_restart_after_stop(self):
        """Handlers created after all previous ones were closed (e.g. by a second
        crawl in the same process) must still get their coroutines executed"""
        for handler_id in (1, 2):
            _ThreadedLoopAdapter.start(handler_id)
            future = _ThreadedLoopAdapter._future_from_coro(asyncio.sleep(0, handler_id))
            assert await asyncio.wait_for(future, timeout=5) == handler_id
            _ThreadedLoopAdapter.stop(handler_id)
        # the queue consumer is scheduled once per loop, not once per restart
        consumers = [
            task
            for task in asyncio.all_tasks(_ThreadedLoopAdapter._loop)
            if task.get_coro().__name__ == "_process_queue"
        ]
        assert len(consumers) == 1

    async def test_restart_after_repeated_stop(self):
        """Stopping a handler twice must not stop the loop again after a restart"""
        _ThreadedLoopAdapter.start(1)
        _ThreadedLoopAdapter.stop(1)
        _ThreadedLoopAdapter.stop(1)
        _ThreadedLoopAdapter.start(2)
        future = _ThreadedLoopAdapter._future_from_coro(asyncio.sleep(0, 2))
        assert await asyncio.wait_for(future, timeout=5) == 2
        _ThreadedLoopAdapter.stop(2)
