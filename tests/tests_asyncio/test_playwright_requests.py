import asyncio
import json
import logging
import platform
from ipaddress import ip_address
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from playwright.async_api import (
    Dialog,
    Error as PlaywrightError,
    Page as PlaywrightPage,
    Response as PlaywrightResponse,
    TimeoutError as PlaywrightTimeoutError,
)
from scrapy import Spider, Request, FormRequest

from scrapy_playwright.handler import DEFAULT_CONTEXT_NAME, _SCRAPY_ASYNC_API
from scrapy_playwright.page import PageMethod

from tests import allow_windows, make_handler, assert_correct_response, BaseTestCase


# A response with two Set-Cookie headers, as returned by Playwright's
# Response.headers_array() and Response.all_headers()
_SET_COOKIE_HEADERS_ARRAY = [
    {"name": "Content-Type", "value": "text/html; charset=utf-8"},
    {"name": "Set-Cookie", "value": "sessionid=abc; Path=/; HttpOnly"},
    {"name": "Set-Cookie", "value": "csrftoken=xyz; Path=/"},
]
_SET_COOKIE_ALL_HEADERS = {
    "content-type": "text/html; charset=utf-8",
    "set-cookie": "sessionid=abc; Path=/; HttpOnly\ncsrftoken=xyz; Path=/",
}


class DialogSpider(Spider):
    """A spider with a method to handle the "dialog" page event"""

    name = "dialog"

    def parse(self, **_kwargs) -> None:
        return None

    async def handle_dialog(self, dialog: Dialog) -> None:
        self.dialog_message = dialog.message
        await dialog.dismiss()


class MixinTestCase(BaseTestCase):
    browser_type: str

    @allow_windows
    async def test_basic_response(self):
        spider = Spider("foo")
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            req = Request(self.static_server.urljoin("/index.html"), meta={"playwright": True})
            resp = await handler._download_request(req, spider)
            assert_correct_response(resp, req)
            assert resp.css("a::text").getall() == [
                "Lorem Ipsum",
                "Infinite Scroll",
                "Quotes JSON",
            ]
            assert resp.ip_address == ip_address(self.static_server.address)

            # at least one log record has a spider attribute
            # (records sent before spider_opened will not have it)
            assert any(getattr(rec, "spider", None) is spider for rec in self.caplog.records)

            if _SCRAPY_ASYNC_API:
                resp2 = await handler.download_request(req)
                assert_correct_response(resp2, req)

    @allow_windows
    async def test_reuse_existing_page(self):
        """A page passed via playwright_page meta is reused."""
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            spider = Spider("foo")
            req1 = Request(
                self.static_server.urljoin("/index.html"),
                meta={"playwright": True, "playwright_include_page": True},
            )
            resp1 = await handler._download_request(req1, spider)
            page = resp1.meta["playwright_page"]
            assert isinstance(page, PlaywrightPage)
            assert page.url == resp1.url
            assert not page.is_closed()

            req2 = Request(
                self.static_server.urljoin("/gallery.html"),
                meta={
                    "playwright": True,
                    "playwright_include_page": True,
                    "playwright_page": page,
                },
            )
            resp2 = await handler._download_request(req2, spider)

        assert_correct_response(resp1, req1)
        assert_correct_response(resp2, req2)
        assert resp2.meta["playwright_page"] is page
        assert page.url == resp2.url
        await page.close()

    @pytest.mark.skipif(not _SCRAPY_ASYNC_API, reason="Requires Scrapy async API")
    @allow_windows
    async def test_non_playwright_request_fallback(self):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            req = Request("http://example.com")  # non-playwright request
            with patch.object(
                handler.__class__.__bases__[0], "download_request", new_callable=AsyncMock
            ) as mock_parent_download:
                await handler.download_request(req)
                mock_parent_download.assert_called_once_with(req)

    @allow_windows
    async def test_post_request(self):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            req = FormRequest(
                self.server.urljoin("/"), meta={"playwright": True}, formdata={"foo": "bar"}
            )
            resp = await handler._download_request(req, Spider("foo"))

            assert_correct_response(resp, req)
            assert "Request body: foo=bar" in resp.text

    @allow_windows
    async def test_timeout_error(self):
        settings_dict = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
            "PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT": 100,
        }
        async with make_handler(settings_dict) as handler:
            req1 = Request(self.server.urljoin("/headers?delay=0.5"), meta={"playwright": True})
            with pytest.raises(PlaywrightTimeoutError) as excinfo:
                await handler._download_request(req1, Spider("foo"))
            assert (
                "scrapy-playwright",
                logging.WARNING,
                f"Closing page due to failed request: {req1}"
                f" exc_type={type(excinfo.value)} exc_msg={str(excinfo.value)}",
            ) in self.caplog.record_tuples

            if _SCRAPY_ASYNC_API:
                req2 = req1.copy()
                with pytest.raises(PlaywrightTimeoutError):
                    await handler.download_request(req2)

    @allow_windows
    async def test_retry_page_content_still_navigating(self):
        if self.browser_type != "chromium":
            pytest.skip("Only Chromium seems to redirect meta tags within the same goto call")

        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            req = Request(self.static_server.urljoin("/redirect.html"), meta={"playwright": True})
            resp = await handler._download_request(req, Spider("foo"))

            assert resp.request is req
            assert resp.url == self.static_server.urljoin("/index.html")  # redirected
            assert resp.status == 200
            assert "playwright" in resp.flags
            assert (
                "scrapy-playwright",
                logging.DEBUG,
                f"Retrying to get content from page '{req.url}', error: 'Unable to retrieve"
                " content because the page is navigating and changing the content.'",
            ) in self.caplog.record_tuples

    @patch("scrapy_playwright.handler.logger")
    @allow_windows
    async def test_route_continue_exception(self, logger):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            scrapy_request = Request(url="https://example.org", method="GET")
            spider = Spider("foo")
            initial_request_done = asyncio.Event()
            req_handler = handler._make_request_handler(
                context_name=DEFAULT_CONTEXT_NAME,
                method=scrapy_request.method,
                url=scrapy_request.url,
                headers=scrapy_request.headers,
                body=None,
                encoding="utf-8",
                spider=spider,
                initial_request_done=initial_request_done,
            )
            route = MagicMock()
            playwright_request = AsyncMock()
            playwright_request.url = scrapy_request.url
            playwright_request.method = scrapy_request.method
            playwright_request.is_navigation_request = MagicMock(return_value=True)
            playwright_request.all_headers.return_value = {}

            # safe error, only warn
            ex = PlaywrightError("Target page, context or browser has been closed")
            route.continue_.side_effect = ex
            await req_handler(route, playwright_request)
            logger.warning.assert_called_with(
                "Failed processing Playwright request: <%s %s> exc_type=%s exc_msg=%s",
                playwright_request.method,
                playwright_request.url,
                type(ex),
                str(ex),
                extra={
                    "spider": spider,
                    "context_name": DEFAULT_CONTEXT_NAME,
                    "scrapy_request_url": scrapy_request.url,
                    "scrapy_request_method": scrapy_request.method,
                    "playwright_request_url": playwright_request.url,
                    "playwright_request_method": playwright_request.method,
                    "exception": ex,
                },
                exc_info=True,
            )

            # unknown errors, re-raise
            route.continue_.side_effect = ZeroDivisionError("asdf")
            with pytest.raises(ZeroDivisionError):
                await req_handler(route, playwright_request)
            route.continue_.side_effect = PlaywrightError("qwerty")
            with pytest.raises(PlaywrightError):
                await req_handler(route, playwright_request)

    @allow_windows
    async def test_event_handler_dialog(self):
        spider = DialogSpider()
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:

            # event handled correctly both as method and as string
            for event_handler in (spider.handle_dialog, "handle_dialog"):
                req = Request(
                    url=self.static_server.urljoin("/index.html"),
                    meta={
                        "playwright": True,
                        "playwright_page_methods": [
                            PageMethod("evaluate", "alert('foobar');"),  # trigger an alert
                        ],
                        "playwright_page_event_handlers": {"dialog": event_handler},
                    },
                )
                await handler._download_request(req, spider)
                assert spider.dialog_message == "foobar"
                del spider.dialog_message  # cleanup for next iteration

            # event handler not found
            req = Request(
                url=self.static_server.urljoin("/index.html"),
                meta={
                    "playwright": True,
                    "playwright_page_event_handlers": {
                        "popup": "missing_method",
                    },
                },
            )
            await handler._download_request(req, spider)
            assert (
                "scrapy-playwright",
                logging.WARNING,
                "Spider 'dialog' does not have a 'missing_method' attribute,"
                " ignoring handler for event 'popup'",
            ) in self.caplog.record_tuples
            assert getattr(spider, "dialog_message", None) is None

    @allow_windows
    async def test_page_goto_kwargs_referer(self):
        if self.browser_type != "chromium":
            pytest.skip("referer as goto kwarg seems to work only with chromium :shrug:")
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            fake_referer = self.server.urljoin("/fake/referer")
            req = Request(
                url=self.server.urljoin("/headers"),
                meta={
                    "playwright": True,
                    "playwright_page_goto_kwargs": {"referer": fake_referer},
                },
            )
            response = await handler._download_request(req, Spider("spider_name"))

        headers = json.loads(response.css("pre::text").get())
        assert headers["Referer"] == fake_referer

    @allow_windows
    async def test_navigation_returns_none(self):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            req = Request(url="about:blank", meta={"playwright": True})
            response = await handler._download_request(req, Spider("spider_name"))

        assert (
            "scrapy-playwright",
            logging.WARNING,
            f"Navigating to {req!r} returned None, the response"
            " will have empty headers and status 200",
        ) in self.caplog.record_tuples
        assert not response.headers
        assert response.status == 200

    @allow_windows
    async def test_abort_requests(self):
        async def should_abort_request_async(request):
            return request.resource_type == "image"

        def should_abort_request_sync(request):
            return request.resource_type == "image"

        predicates = [lambda request: request.resource_type == "image"]
        if self.browser_type == "chromium":
            predicates += [should_abort_request_async, should_abort_request_sync]
        for predicate in predicates:
            settings_dict = {
                "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
                "PLAYWRIGHT_ABORT_REQUEST": predicate,
            }
            async with make_handler(settings_dict) as handler:
                req = Request(
                    url=self.static_server.urljoin("/gallery.html"),
                    meta={"playwright": True},
                )
                await handler._download_request(req, Spider("foo"))

                req_prefix = "playwright/request_count"
                resp_prefix = "playwright/response_count"
                assert handler.stats.get_value(f"{req_prefix}/resource_type/document") == 1
                assert handler.stats.get_value(f"{req_prefix}/resource_type/image") == 3
                assert handler.stats.get_value(f"{resp_prefix}/resource_type/document") == 1
                assert handler.stats.get_value(f"{resp_prefix}/resource_type/image") is None
                assert handler.stats.get_value(f"{req_prefix}/aborted") == 3

    @allow_windows
    async def test_page_initialization_ok(self):
        async def init_page(page, _request):
            await page.set_extra_http_headers({"Extra-Header": "Qwerty"})

        settings_dict = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
            "PLAYWRIGHT_PROCESS_REQUEST_HEADERS": None,
        }
        async with make_handler(settings_dict) as handler:
            req = Request(
                url=self.server.urljoin("/headers"),
                meta={"playwright": True, "playwright_page_init_callback": init_page},
            )
            response = await handler._download_request(req, Spider("spider_name"))
        assert response.status == 200
        headers = json.loads(response.css("pre::text").get())
        headers = {key.lower(): value for key, value in headers.items()}
        assert headers["extra-header"] == "Qwerty"

    @allow_windows
    async def test_page_initialization_fail(self):
        async def init_page(page, _request, _missing):
            await page.set_extra_http_headers({"Extra-Header": "Qwerty"})

        settings_dict = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
            "PLAYWRIGHT_PROCESS_REQUEST_HEADERS": None,
        }
        async with make_handler(settings_dict) as handler:
            req = Request(
                url=self.server.urljoin("/headers"),
                meta={"playwright": True, "playwright_page_init_callback": init_page},
            )
            response = await handler._download_request(req, Spider("spider_name"))
        assert response.status == 200
        headers = json.loads(response.css("pre::text").get())
        headers = {key.lower(): value for key, value in headers.items()}
        assert "extra-header" not in headers
        for entry in self.caplog.record_tuples:
            if "Page init callback exception for" in entry[2]:
                assert entry[0] == "scrapy-playwright"
                assert entry[1] == logging.WARNING
                assert f"[Context=default] Page init callback exception for {req!r}" in entry[2]
                assert "init_page() missing 1 required positional argument: '_missing'" in entry[2]

    @allow_windows
    async def test_redirect(self):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            req = Request(
                url=self.server.urljoin("/redirect2"),
                meta={"playwright": True},
            )
            response = await handler._download_request(req, Spider("spider_name"))

        assert response.url == self.server.urljoin("/headers")
        assert response.meta["redirect_times"] == 2
        assert response.meta["redirect_reasons"] == [302, 301]
        assert response.meta["redirect_urls"] == [
            self.server.urljoin("/redirect2"),
            self.server.urljoin("/redirect"),
        ]

    @allow_windows
    async def test_request_logger(self):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            with self.caplog.at_level(logging.DEBUG + 1, logger="scrapy-playwright"):
                with patch("scrapy_playwright.handler._make_request_logger") as mock_logger:
                    req = Request(
                        url=self.server.urljoin("/index.html"), meta={"playwright": True}
                    )
                    await handler._download_request(req, Spider("foo"))
            msg = f"[Context=default] Request: <{req.method} {req.url}> (resource type: document)"  # noqa: E501
            assert not any(rec.message == msg for rec in self.caplog.records)
            mock_logger.assert_not_called()

            self.caplog.set_level(logging.DEBUG, "scrapy-playwright")
            req = Request(url=self.server.urljoin("/index.html"), meta={"playwright": True})
            await handler._download_request(req, Spider("foo"))
            msg = f"[Context=default] Request: <{req.method} {req.url}> (resource type: document)"  # noqa: E501
            assert any(rec.message == msg for rec in self.caplog.records)

    @allow_windows
    async def test_response_logger(self):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            with self.caplog.at_level(logging.DEBUG + 1, logger="scrapy-playwright"):
                with patch("scrapy_playwright.handler._make_response_logger") as mock_logger:
                    req = Request(
                        url=self.server.urljoin("/index.html"), meta={"playwright": True}
                    )
                    response = await handler._download_request(req, Spider("foo"))
            debug_message = f"[Context=default] Response: <{response.status} {response.url}>"
            assert not any(rec.message == debug_message for rec in self.caplog.records)
            mock_logger.assert_not_called()

            self.caplog.set_level(logging.DEBUG, "scrapy-playwright")
            request = Request(url=self.server.urljoin("/index.html"), meta={"playwright": True})
            response = await handler._download_request(request, Spider("foo"))
            debug_message = f"[Context=default] Response: <{response.status} {response.url}>"
            assert any(rec.message == debug_message for rec in self.caplog.records)

    @allow_windows
    async def test_download_file_ok(self):
        settings_dict = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
        }
        async with make_handler(settings_dict) as handler:
            request = Request(
                url=self.server.urljoin("mancha.pdf"),
                meta={"playwright": True},
            )
            response = await handler._download_request(request, Spider("foo"))
            assert response.meta["playwright_suggested_filename"] == "mancha.pdf"
            assert response.body.startswith(b"%PDF-1.5")
            assert response.headers.get("Content-Type") == b"application/pdf"
            assert handler.stats.get_value("playwright/download_count") == 1

    @allow_windows
    async def test_download_empty_file(self):
        settings_dict = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
        }
        async with make_handler(settings_dict) as handler:
            request = Request(
                url=self.server.urljoin("/empty.txt"),
                meta={"playwright": True},
            )
            response = await handler._download_request(request, Spider("foo"))
            assert response.url == request.url
            assert response.body == b""
            assert response.meta["playwright_suggested_filename"] == "empty.txt"
            assert response.headers.get("Content-Type") == b"text/plain"
            assert handler.stats.get_value("playwright/download_count") == 1

    @allow_windows
    async def test_download_file_delay_ok(self):
        settings_dict = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
            "PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT": 0,
        }
        async with make_handler(settings_dict) as handler:
            request = Request(
                url=self.server.urljoin("/mancha.pdf?delay=0.5"),
                meta={"playwright": True},
            )
            response = await handler._download_request(request, Spider("foo"))
            assert response.meta["playwright_suggested_filename"] == "mancha.pdf"
            assert response.body.startswith(b"%PDF-1.5")
            assert handler.stats.get_value("playwright/download_count") == 1

    @allow_windows
    async def test_download_file_delay_error(self):
        settings_dict = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
            "PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT": 100,
            "PLAYWRIGHT_DOWNLOAD_TIMEOUT": 100,
        }
        async with make_handler(settings_dict) as handler:
            request = Request(
                url=self.server.urljoin("/mancha.pdf?delay=0.5"),
                meta={"playwright": True},
            )
            with pytest.raises(PlaywrightError) as excinfo:
                await handler._download_request(request, Spider("foo"))
            assert (
                "scrapy-playwright",
                logging.WARNING,
                f"Closing page due to failed request: {request}"
                f" exc_type={type(excinfo.value)} exc_msg={str(excinfo.value)}",
            ) in self.caplog.record_tuples

    @allow_windows
    async def test_download_file_failure(self):
        if self.browser_type != "chromium":
            pytest.skip("Test only on Chromium")

        async def cancel_download(download):
            await download.cancel()

        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            request = Request(
                url=self.server.urljoin("/mancha.pdf?content_length_multiplier=1000"),
                meta={
                    "playwright": True,
                    "playwright_event_handlers": {"download": cancel_download},
                },
            )
            with pytest.raises(RuntimeError) as excinfo:
                await handler._download_request(request, Spider("foo"))
            assert (
                "scrapy-playwright",
                logging.WARNING,
                f"Closing page due to failed request: {request}"
                f" exc_type={type(excinfo.value)} exc_msg={str(excinfo.value)}",
            ) in self.caplog.record_tuples

    @allow_windows
    async def test_fail_status_204(self):
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            request = Request(
                url=self.server.urljoin("/status/204"),
                meta={"playwright": True},
            )
            with pytest.raises(PlaywrightError) as excinfo:
                await handler._download_request(request, Spider("foo"))
            assert (
                "scrapy-playwright",
                logging.WARNING,
                f"Closing page due to failed request: {request}"
                f" exc_type={type(excinfo.value)} exc_msg={str(excinfo.value)}",
            ) in self.caplog.record_tuples

    @allow_windows
    async def test_err_aborted_without_download_does_not_hang(self):
        """net::ERR_ABORTED without a download event must not deadlock.

        When Chromium aborts a navigation for a non-download reason (e.g. a
        JS challenge redirecting mid-load), neither the "response" nor
        the "download" page event fires. The handler was previously waiting
        on the download_started event, hence blocking forever.

        Current behaviour is to propagate the original Playwright Error after
        {PLAYWRIGHT_DOWNLOAD_TIMEOUT} milliseconds. The test wraps the call in
        ``asyncio.wait_for``, a TimeoutError here means a deadlock is occurring.
        """
        if self.browser_type != "chromium":
            pytest.skip("net::ERR_ABORTED deadlock only affects Chromium")

        mock_page = MagicMock()
        mock_page.goto = AsyncMock(side_effect=PlaywrightError("net::ERR_ABORTED"))

        settings = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
            "PLAYWRIGHT_DOWNLOAD_TIMEOUT": 100,
        }
        async with make_handler(settings) as handler:
            request = Request("https://example.com", meta={"playwright": True})
            with pytest.raises(PlaywrightError):
                await asyncio.wait_for(
                    handler._get_response_and_download(request, mock_page, Spider("foo")),
                    timeout=1.0,  # bigger than PLAYWRIGHT_DOWNLOAD_TIMEOUT (1000ms = 1s)
                )

    @allow_windows
    async def test_download_ready_timeout(self):
        """Download starts (response fires) but never finishes within the timeout.

        When a navigation raises PlaywrightError and the response event fires
        (so download_started is set and the response status is not 204), but the
        download event never fires, the handler should time out waiting for
        download_ready and re-raise the original PlaywrightError.
        """
        listeners = {}

        def register_listener(event, callback):
            listeners[event] = callback

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers_array = AsyncMock(return_value=[])

        playwright_error = PlaywrightError("Download is starting")

        async def mock_goto(*_args, **_kwargs):
            asyncio.create_task(listeners["response"](mock_response))
            await asyncio.sleep(0)  # let the response task set download_started
            raise playwright_error

        mock_page = MagicMock()
        mock_page.on = MagicMock(side_effect=register_listener)
        mock_page.goto = mock_goto

        settings = {
            "PLAYWRIGHT_BROWSER_TYPE": self.browser_type,
            "PLAYWRIGHT_DOWNLOAD_TIMEOUT": 100,
        }
        async with make_handler(settings) as handler:
            request = Request("https://example.com", meta={"playwright": True})
            with pytest.raises(PlaywrightError) as excinfo:
                await asyncio.wait_for(
                    handler._get_response_and_download(request, mock_page, Spider("foo")),
                    timeout=1.0,  # bigger than PLAYWRIGHT_DOWNLOAD_TIMEOUT (100ms)
                )
            assert excinfo.value is playwright_error

    @allow_windows
    async def test_repeated_response_headers(self):
        """Each Set-Cookie line of the Playwright response is a separate header value."""
        mock_response = MagicMock(spec=PlaywrightResponse)
        mock_response.status = 200
        mock_response.request.redirected_from = None
        mock_response.headers_array = AsyncMock(return_value=_SET_COOKIE_HEADERS_ARRAY)
        mock_response.all_headers = AsyncMock(return_value=_SET_COOKIE_ALL_HEADERS)
        mock_response.security_details = AsyncMock(return_value=None)
        mock_response.server_addr = AsyncMock(return_value=None)

        mock_page = MagicMock()
        mock_page.goto = AsyncMock(return_value=mock_response)
        mock_page.content = AsyncMock(return_value="<html><body>ok</body></html>")
        mock_page.close = AsyncMock()
        mock_page.url = "https://example.com/"

        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            request = Request("https://example.com/", meta={"playwright": True})
            response = await handler._download_request_with_page(request, mock_page, Spider("foo"))
            assert response.headers.getlist("Set-Cookie") == [
                b"sessionid=abc; Path=/; HttpOnly",
                b"csrftoken=xyz; Path=/",
            ]
            assert response.headers.get("Content-Type") == b"text/html; charset=utf-8"

    @allow_windows
    async def test_repeated_download_headers(self):
        """Each Set-Cookie line of a download response is a separate header value."""
        listeners = {}

        def register_listener(event, callback):
            listeners[event] = callback

        mock_response = MagicMock()
        mock_response.status = 200
        mock_response.headers_array = AsyncMock(return_value=_SET_COOKIE_HEADERS_ARRAY)
        mock_response.all_headers = AsyncMock(return_value=_SET_COOKIE_ALL_HEADERS)

        mock_download = MagicMock()
        mock_download.failure = AsyncMock(return_value=None)
        mock_download.path = AsyncMock(
            return_value=MagicMock(read_bytes=MagicMock(return_value=b"file content"))
        )
        mock_download.url = "https://example.com/file.txt"
        mock_download.suggested_filename = "file.txt"

        async def mock_goto(*_args, **_kwargs):
            await listeners["response"](mock_response)
            asyncio.create_task(listeners["download"](mock_download))
            raise PlaywrightError("Download is starting")

        mock_page = MagicMock()
        mock_page.on = MagicMock(side_effect=register_listener)
        mock_page.goto = mock_goto
        mock_page.content = AsyncMock(return_value="<html><body></body></html>")
        mock_page.close = AsyncMock()

        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            request = Request("https://example.com/file.txt", meta={"playwright": True})
            response = await handler._download_request_with_page(request, mock_page, Spider("foo"))
            assert response.url == "https://example.com/file.txt"
            assert response.body == b"file content"
            assert response.headers.getlist("Set-Cookie") == [
                b"sessionid=abc; Path=/; HttpOnly",
                b"csrftoken=xyz; Path=/",
            ]

    @allow_windows
    async def test_response_attributes_when_playwright_error(self):
        collected_error = PlaywrightError(
            "The object has been collected to prevent unbounded heap growth."
        )
        async with make_handler({"PLAYWRIGHT_BROWSER_TYPE": self.browser_type}) as handler:
            request = Request(
                url=self.server.urljoin("/headers"),
                meta={"playwright": True},
            )
            with (
                patch(
                    "playwright.async_api._generated.Response.security_details",
                    new_callable=AsyncMock,
                    side_effect=collected_error,
                ),
                patch(
                    "playwright.async_api._generated.Response.server_addr",
                    new_callable=AsyncMock,
                    side_effect=collected_error,
                ),
            ):
                response = await handler._download_request(request, Spider("foo"))

        assert response.status == 200
        assert "playwright_security_details" not in request.meta
        assert response.ip_address is None


class TestCaseChromium(IsolatedAsyncioTestCase, MixinTestCase):
    browser_type = "chromium"


class TestCaseFirefox(IsolatedAsyncioTestCase, MixinTestCase):
    browser_type = "firefox"


@pytest.mark.skipif(platform.system() != "Darwin", reason="Test WebKit only on Darwin")
class TestCaseWebkit(IsolatedAsyncioTestCase, MixinTestCase):
    browser_type = "webkit"
