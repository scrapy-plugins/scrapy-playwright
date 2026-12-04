import platform
import warnings
from asyncio.subprocess import Process as AsyncioProcess
from unittest import IsolatedAsyncioTestCase
from unittest.mock import MagicMock, patch

import pytest
from playwright.async_api import PlaywrightContextManager
from scrapy.exceptions import NotConfigured
from scrapy.extensions import memusage

from scrapy_playwright.memusage import ScrapyPlaywrightMemoryUsageExtension, _get_transport
from scrapy_playwright.handler import ScrapyPlaywrightDownloadHandler


# scrapy.mail is deprecated since Scrapy 2.15 and may be removed in a future
# release. Import it once here (suppressing the warning) so that setUp can
# patch MailSender on the class object itself where needed.
with warnings.catch_warnings():
    warnings.simplefilter("ignore")
    try:
        from scrapy.mail import MailSender  # pylint: disable=ungrouped-imports
    except ImportError:
        MailSender = None  # type: ignore[assignment,misc]


SCHEMA_PID_MAP = {"http": 123, "https": 456}


def mock_crawler_with_handlers(client: bool = False) -> MagicMock:
    handlers = {"unused": MagicMock()}
    for schema, pid in SCHEMA_PID_MAP.items():
        process = MagicMock()
        process.pid = pid
        handlers[schema] = MagicMock(spec=ScrapyPlaywrightDownloadHandler)
        handlers[schema].browser_provider = MagicMock()
        provider = handlers[schema].browser_provider
        context_manager = provider.playwright_context_manager
        if client:  # playwright >= 1.65
            context_manager._client._transport._proc = process
        else:
            context_manager._client = None
            context_manager._connection._transport._proc = process
    crawler = MagicMock()
    crawler.engine.downloader.handlers._handlers = handlers
    return crawler


def raise_import_error(*args, **kwargs):
    raise ImportError


class MockMemoryInfo:
    rss = 999


@pytest.mark.skipif(
    platform.system() == "Windows",
    reason="resource stdlib module is not available on Windows",
)
class TestMemoryUsageExtension(IsolatedAsyncioTestCase):
    def setUp(self):
        if MailSender is None:
            self._mail_sender_patcher = None
        elif hasattr(memusage, "MailSender"):
            self._mail_sender_patcher = patch("scrapy.extensions.memusage.MailSender")
            self._mail_sender_patcher.start()
        else:
            self._mail_sender_patcher = patch.object(MailSender, "from_crawler")
            self._mail_sender_patcher.start()

    def tearDown(self):
        if self._mail_sender_patcher is not None:
            self._mail_sender_patcher.stop()

    async def test_process_availability(self):
        """The main node process should be accessible from the context manager"""
        ctx_manager = PlaywrightContextManager()
        await ctx_manager.start()
        assert isinstance(_get_transport(ctx_manager)._proc, AsyncioProcess)
        await ctx_manager.__aexit__()

    @patch("scrapy_playwright.memusage.import_module", side_effect=raise_import_error)
    async def test_psutil_not_available_extension_disabled(self, _import_module):
        crawler = MagicMock()
        with pytest.raises(NotConfigured):
            ScrapyPlaywrightMemoryUsageExtension(crawler)

    async def test_get_process_ids_ok(self):
        for client in (False, True):
            crawler = mock_crawler_with_handlers(client=client)
            extension = ScrapyPlaywrightMemoryUsageExtension(crawler)
            assert extension._get_main_process_ids() == list(SCHEMA_PID_MAP.values())

    async def test_get_process_ids_error(self):
        crawler = mock_crawler_with_handlers()
        crawler.engine.downloader.handlers._handlers = MagicMock()
        crawler.engine.downloader.handlers._handlers.values.side_effect = raise_import_error
        extension = ScrapyPlaywrightMemoryUsageExtension(crawler)
        assert extension._get_main_process_ids() == []

    async def test_get_descendant_processes(self):
        p1 = MagicMock()
        p2 = MagicMock()
        p3 = MagicMock()
        p4 = MagicMock()
        p2.children.return_value = [p3, p4]
        p1.children.return_value = [p2]
        crawler = MagicMock()
        extension = ScrapyPlaywrightMemoryUsageExtension(crawler)
        assert extension._get_descendant_processes(p1) == [p2, p3, p4]

    async def test_get_total_process_size(self):
        crawler = MagicMock()
        extension = ScrapyPlaywrightMemoryUsageExtension(crawler)
        extension.psutil = MagicMock()
        extension.psutil.Process.return_value.memory_info.return_value = MockMemoryInfo()
        extension._get_main_process_ids = MagicMock(return_value=[1, 2, 3])
        expected_size = MockMemoryInfo().rss * len(extension._get_main_process_ids())
        assert extension._get_total_playwright_process_memory() == expected_size

    async def test_get_virtual_size_sum(self):
        crawler = MagicMock()
        extension = ScrapyPlaywrightMemoryUsageExtension(crawler)
        parent_cls_extension = memusage.MemoryUsage(crawler)
        extension._get_total_playwright_process_memory = MagicMock(return_value=123)
        assert extension.get_virtual_size() == parent_cls_extension.get_virtual_size() + 123
