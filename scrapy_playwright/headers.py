"""
This module includes functions to process request headers.
Refer to the PLAYWRIGHT_PROCESS_REQUEST_HEADERS setting for more information.
"""

from typing import Dict
from urllib.parse import urlparse

from playwright.async_api import Request as PlaywrightRequest
from scrapy.http import Headers


async def use_scrapy_headers(
    *,
    browser_type_name: str,
    playwright_request: PlaywrightRequest,
    scrapy_request_data: dict,
) -> Dict[str, str]:
    """Scrapy headers take precedence over Playwright headers for navigation requests.
    For non-navigation requests, only User-Agent is taken from the Scrapy headers."""

    scrapy_headers: Headers = scrapy_request_data["headers"]
    playwright_headers = await playwright_request.all_headers()

    if playwright_request.is_navigation_request():
        # Scrapy >= 2.20 keeps the header name case as given
        encoding = scrapy_headers.encoding
        scrapy_headers_str: Dict[str, str] = {
            key.lower().decode(encoding, errors="replace"): (
                b",".join(values).decode(encoding, errors="replace")
            )
            for key, values in scrapy_headers.items()
        }

        # Scrapy's user agent has priority over Playwright's
        scrapy_headers_str.setdefault("user-agent", playwright_headers.get("user-agent"))

        # if referer header is set via playwright_page_goto_kwargs
        if referer := playwright_headers.get("referer"):
            scrapy_headers_str.setdefault("referer", referer)

        # otherwise it fails with playwright.helper.Error: NS_ERROR_NET_RESET
        if browser_type_name == "firefox":
            scrapy_headers_str["host"] = urlparse(playwright_request.url).netloc

        return scrapy_headers_str

    # override user agent, for consistency with other requests
    if user_agent := scrapy_headers.get("User-Agent"):
        playwright_headers["user-agent"] = user_agent.decode(
            scrapy_headers.encoding, errors="replace"
        )
    return playwright_headers
