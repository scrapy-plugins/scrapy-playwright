"""
This module includes functions to process request headers.
Refer to the PLAYWRIGHT_PROCESS_REQUEST_HEADERS setting for more information.
"""

from typing import Any, Dict
from urllib.parse import urlparse

from playwright.async_api import Request as PlaywrightRequest
from scrapy.http import Headers


_MISSING = object()


class _CaseInsensitiveDict(Dict[str, str]):
    """Keys keep their case, lookups ignore it, like the dict returned by
    Headers.to_unicode_dict(). Keys are matched by comparing them, so there is
    no extra state to keep in sync, e.g. when copying."""

    __slots__ = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__()
        self.update(*args, **kwargs)

    def _stored_key(self, key: Any) -> Any:
        if isinstance(key, str):
            lower_key = key.lower()
            for stored_key in self:
                if stored_key.lower() == lower_key:
                    return stored_key
        return key

    def __getitem__(self, key: Any) -> str:
        return super().__getitem__(self._stored_key(key))

    def __setitem__(self, key: str, value: str) -> None:
        if key in self:
            del self[key]
        super().__setitem__(key, value)

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(self._stored_key(key))

    def __contains__(self, key: object) -> bool:
        return super().__contains__(self._stored_key(key))

    def get(self, key: Any, default: Any = None) -> Any:
        return super().get(self._stored_key(key), default)

    def setdefault(self, key: str, default: Any = None) -> Any:
        if key not in self:
            self[key] = default
        return self[key]

    def pop(self, key: Any, default: Any = _MISSING) -> Any:
        if default is _MISSING:
            return super().pop(self._stored_key(key))
        return super().pop(self._stored_key(key), default)

    def update(self, *args: Any, **kwargs: Any) -> None:
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def __or__(self, other: Any) -> Any:
        if not isinstance(other, dict):
            return NotImplemented
        result = self.copy()
        result.update(other)
        return result

    def __ior__(self, other: Any) -> Any:
        self.update(other)
        return self

    def copy(self) -> "_CaseInsensitiveDict":
        return type(self)(self)

    __copy__ = copy


def _scrapy_headers_to_dict(headers: Headers) -> Dict[str, str]:
    """Same as Headers.to_unicode_dict(), deprecated in Scrapy 2.20: repeated
    headers are merged into a single comma-separated value."""
    result = _CaseInsensitiveDict()
    for key, values in headers.items():
        result[key.decode(headers.encoding, errors="replace")] = b",".join(values).decode(
            headers.encoding, errors="replace"
        )
    return result


async def use_scrapy_headers(
    *,
    browser_type_name: str,
    playwright_request: PlaywrightRequest,
    scrapy_request_data: dict,
) -> Dict[str, str]:
    """Scrapy headers take precedence over Playwright headers for navigation requests.
    For non-navigation requests, only User-Agent is taken from the Scrapy headers."""

    scrapy_headers_str = _scrapy_headers_to_dict(scrapy_request_data["headers"])
    playwright_headers = await playwright_request.all_headers()

    # Scrapy's user agent has priority over Playwright's
    scrapy_headers_str.setdefault("user-agent", playwright_headers.get("user-agent"))

    if playwright_request.is_navigation_request():
        # if referer header is set via playwright_page_goto_kwargs
        if referer := playwright_headers.get("referer"):
            scrapy_headers_str.setdefault("referer", referer)

        # otherwise it fails with playwright.helper.Error: NS_ERROR_NET_RESET
        if browser_type_name == "firefox":
            scrapy_headers_str["host"] = urlparse(playwright_request.url).netloc

        return scrapy_headers_str

    # override user agent, for consistency with other requests
    if scrapy_headers_str.get("user-agent"):
        playwright_headers["user-agent"] = scrapy_headers_str["user-agent"]
    return playwright_headers
