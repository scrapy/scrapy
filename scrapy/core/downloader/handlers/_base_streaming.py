from __future__ import annotations

import asyncio
import base64
import logging
import time
from abc import abstractmethod
from contextlib import AsyncExitStack
from io import BytesIO
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    ClassVar,
    Generic,
    NoReturn,
    NotRequired,
    TypedDict,
    TypeVar,
)
from urllib.parse import quote, urlsplit

from w3lib.url import add_http_if_no_scheme

from scrapy import Request, signals
from scrapy.exceptions import (
    DownloadCancelledError,
    DownloadTimeoutError,
    NotConfigured,
    ResponseDataLossError,
)
from scrapy.http import Headers
from scrapy.http.headers import _sort_header_items
from scrapy.utils._download_handlers import (
    check_stop_download,
    get_dataloss_msg,
    get_maxsize_msg,
    get_warnsize,
    get_warnsize_msg,
    make_response,
    normalize_bind_address,
)
from scrapy.utils.asyncio import is_asyncio_available

from ._base_http import BaseHttpDownloadHandler

if TYPE_CHECKING:
    import os
    from collections.abc import AsyncIterable
    from contextlib import AbstractAsyncContextManager
    from ipaddress import IPv4Address, IPv6Address

    from _typeshed import SizedBuffer

    from scrapy.crawler import Crawler
    from scrapy.http import Response


logger = logging.getLogger(__name__)

_ResponseT = TypeVar("_ResponseT")


class _BaseResponseArgs(TypedDict):
    status: int
    url: str
    headers: Headers
    certificate: NotRequired[Any]
    ip_address: NotRequired[IPv4Address | IPv6Address | None]
    protocol: str | None
    body_file: NotRequired[str | os.PathLike[str] | None]


class BaseStreamingDownloadHandler(BaseHttpDownloadHandler, Generic[_ResponseT]):
    """A base class for HTTP download handlers that follow the streaming logic flow."""

    _DEFAULT_CONNECT_TIMEOUT: ClassVar[float] = 10
    experimental: ClassVar[bool] = False
    # require subclasses to disable proxies explicitly with an explanation
    supports_proxies: ClassVar[bool] = True
    supports_per_request_bindaddress: ClassVar[bool] = False

    def __init__(self, crawler: Crawler):
        if not is_asyncio_available():  # pragma: no cover
            raise NotConfigured(f"{type(self).__name__} requires the asyncio support.")
        self._check_deps_installed()
        super().__init__(crawler)
        if self.experimental:
            logger.warning(
                f"{type(self).__name__} is experimental and is not recommended for production use."
            )
        self._bind_address = normalize_bind_address(
            crawler.settings.get("DOWNLOAD_BIND_ADDRESS")
        )
        self._proxy_auth_encoding: str = crawler.settings.get("HTTPPROXY_AUTH_ENCODING")

    @abstractmethod
    def _make_request(
        self, request: Request, timeout: float
    ) -> AbstractAsyncContextManager[_ResponseT]:
        """Return an async context manager yielding the library-specific response.

        Exceptions raised by the library should be reraised as Scrapy-specific ones.
        """
        raise NotImplementedError

    @staticmethod
    @abstractmethod
    def _extract_headers(response: _ResponseT) -> Headers:
        """Convert library-specific response headers to a
        :class:`~scrapy.http.headers.Headers` object."""
        raise NotImplementedError

    @staticmethod
    @abstractmethod
    def _build_base_response_args(
        response: _ResponseT, request: Request, headers: Headers
    ) -> _BaseResponseArgs:
        """Build kwargs for :func:`scrapy.utils._download_handlers.make_response`."""
        raise NotImplementedError

    @staticmethod
    @abstractmethod
    def _iter_body_chunks(response: _ResponseT) -> AsyncIterable[SizedBuffer]:
        """Return an async iterable yielding body chunks from the response."""
        raise NotImplementedError

    @staticmethod
    @abstractmethod
    def _is_dataloss_exception(exc: Exception) -> bool:
        """Return True if ``exc`` represents dataloss."""
        raise NotImplementedError

    @staticmethod
    @abstractmethod
    def _is_timeout_exception(exc: Exception) -> bool:
        """Return True if ``exc`` represents the download timeout being hit
        while reading the response body."""
        raise NotImplementedError

    @staticmethod
    def _check_deps_installed() -> None:
        """Raise NotConfigured if the required deps are not installed."""

    def _log_tls_info(self, response: _ResponseT, request: Request) -> None:
        """Log TLS connection details, if possible."""

    def _open_body_buffer(self, response: _ResponseT, request: Request) -> BinaryIO:
        """Return a file object to write the response body into."""
        if body_file := request.meta.get("body_file"):
            return Path(body_file).open("wb")
        return BytesIO()

    def _get_body(
        self, buffer: BinaryIO, response: _ResponseT, request: Request
    ) -> bytes:
        """Return the response body given the *buffer* it was written into."""
        if request.meta.get("body_file"):
            return b""
        assert isinstance(buffer, BytesIO)
        return buffer.getvalue()

    async def download_request(self, request: Request) -> Response:
        if not self.supports_proxies and request.meta.get("proxy"):
            raise NotImplementedError(f"{type(self).__name__} doesn't support proxies.")
        if not self.supports_per_request_bindaddress and request.meta.get(
            "bindaddress"
        ):
            logger.error(
                f"The 'bindaddress' request meta key is not supported by"
                f" {type(self).__name__} and will be ignored."
            )
        timeout: float = (
            request.meta.get("download_timeout") or self._DEFAULT_CONNECT_TIMEOUT
        )
        deadline = asyncio.get_running_loop().time() + timeout
        start_time = time.monotonic()
        try:
            async with AsyncExitStack() as stack:
                async with asyncio.timeout_at(deadline):
                    response = await stack.enter_async_context(
                        self._make_request(request, timeout)
                    )
                request.meta["download_latency"] = time.monotonic() - start_time
                return await self._read_response(response, request, deadline)
        except TimeoutError as e:
            raise DownloadTimeoutError(
                f"Getting {request.url} took longer than {timeout} seconds."
            ) from e

    async def _read_response(
        self, response: _ResponseT, request: Request, deadline: float
    ) -> Response:
        maxsize: int = request.meta.get("download_maxsize", self._default_maxsize)
        warnsize = get_warnsize(request.meta, self._default_warnsize)

        headers = self._extract_headers(response)
        content_length = headers.get("Content-Length")
        expected_size = int(content_length) if content_length is not None else None
        if maxsize and expected_size and expected_size > maxsize:
            self._cancel_maxsize(expected_size, maxsize, request, expected=True)

        reached_warnsize = False
        if warnsize and expected_size and expected_size > warnsize:
            reached_warnsize = True
            logger.warning(
                get_warnsize_msg(expected_size, warnsize, request, expected=True)
            )

        make_response_base_args = self._build_base_response_args(
            response, request, headers
        )
        make_response_base_args["body_file"] = request.meta.get("body_file")

        if self._tls_verbose_logging:
            self._log_tls_info(response, request)

        with self._open_body_buffer(response, request) as response_body:
            if stop_download := check_stop_download(
                signals.headers_received,
                self.crawler,
                request,
                headers=headers,
                body_length=expected_size,
            ):
                return make_response(
                    **make_response_base_args,
                    stop_download=stop_download,
                )

            bytes_received = 0
            try:
                async with asyncio.timeout_at(deadline):
                    async for chunk in self._iter_body_chunks(response):
                        response_body.write(chunk)
                        bytes_received += len(chunk)

                        if stop_download := check_stop_download(
                            signals.bytes_received, self.crawler, request, data=chunk
                        ):
                            return make_response(
                                **make_response_base_args,
                                body=self._get_body(response_body, response, request),
                                stop_download=stop_download,
                            )

                        if maxsize and bytes_received > maxsize:
                            response_body.truncate(0)
                            self._cancel_maxsize(
                                bytes_received, maxsize, request, expected=False
                            )

                        if (
                            warnsize
                            and bytes_received > warnsize
                            and not reached_warnsize
                        ):
                            reached_warnsize = True
                            logger.warning(
                                get_warnsize_msg(
                                    bytes_received, warnsize, request, expected=False
                                )
                            )
            except Exception as e:
                return self._handle_body_exception(
                    e,
                    request,
                    make_response_base_args,
                    self._get_body(response_body, response, request),
                )

            return make_response(
                **make_response_base_args,
                body=self._get_body(response_body, response, request),
            )

    def _handle_body_exception(
        self,
        exc: Exception,
        request: Request,
        make_response_base_args: _BaseResponseArgs,
        body: bytes,
    ) -> Response:
        """Turn an exception raised while reading the response body into a
        partial response, if the request allows for it, or reraise it."""
        is_dataloss = self._is_dataloss_exception(exc)
        # TimeoutError also comes from the deadline set in download_request()
        is_timeout = isinstance(exc, TimeoutError) or self._is_timeout_exception(exc)
        if not is_dataloss and not is_timeout:
            raise exc
        fail_on_dataloss: bool = request.meta.get(
            "download_fail_on_dataloss", self._fail_on_dataloss
        )
        if not fail_on_dataloss:
            return make_response(
                **make_response_base_args, body=body, flags=["dataloss"]
            )
        if not is_dataloss:
            # let the timeout be reported as usual
            raise exc
        if not self._fail_on_dataloss_warned:
            logger.warning(get_dataloss_msg(request.url))
            self._fail_on_dataloss_warned = True
        raise ResponseDataLossError(str(exc)) from exc

    def _request_headers(self, request: Request) -> Headers:
        """Get a prepared copy of the request headers.

        This removes the Proxy-Authorization header and applies the header
        order.
        """
        headers = request.headers.copy()
        headers.pop(b"Proxy-Authorization", None)
        if order := self._get_header_order(request):
            headers = Headers(
                _sort_header_items(headers.items(), order),
                encoding=headers.encoding,
            )
        return headers

    def _utf8_request_headers(self, request: Request) -> list[tuple[str, str]]:
        """Get a prepared copy of the request headers as ``(name, value)`` str
        pairs, for libraries that can only send UTF-8.

        Bytes that are not valid UTF-8 are replaced with U+FFFD, with a
        warning.
        """
        pairs: list[tuple[str, str]] = []
        for name, value in self._request_headers(request).raw:
            try:
                pairs.append((name.decode(), value.decode()))
            except UnicodeDecodeError:
                str_name = name.decode(errors="replace")
                logger.warning(
                    f"The {str_name} header of {request} is not valid UTF-8,"
                    f" which {type(self).__name__} cannot send. Sending it"
                    f" with U+FFFD in place of the invalid bytes."
                )
                pairs.append((str_name, value.decode(errors="replace")))
        return pairs

    def _get_bind_address_host(self) -> str | None:
        """Return the host portion of the bind address.

        Needed for handlers that don't support the bind port.
        """
        if self._bind_address is None:
            return None
        host, port = self._bind_address
        if port != 0:
            logger.warning(
                "DOWNLOAD_BIND_ADDRESS specifies a port (%s), but %s does not "
                "support binding to a specific local port. Ignoring the port "
                "and binding only to %r.",
                port,
                type(self).__name__,
                host,
            )
        return host

    @staticmethod
    def _cancel_maxsize(
        size: int, limit: int, request: Request, *, expected: bool
    ) -> NoReturn:
        warning_msg = get_maxsize_msg(size, limit, request, expected=expected)
        logger.warning(warning_msg)
        raise DownloadCancelledError(warning_msg)

    @staticmethod
    def _extract_proxy(request: Request) -> tuple[str | None, str | None]:
        """Return a tuple of the proxy URL with a scheme and the value of the
        Proxy-Authorization header.

        This is useful for handlers that take the proxy headers separately.
        """
        proxy: str | None = request.meta.get("proxy")
        if not proxy:
            return None, None
        proxy = add_http_if_no_scheme(proxy)
        auth_header: bytes | None = request.headers.get(b"Proxy-Authorization")
        return proxy, auth_header.decode("ascii") if auth_header else None

    def _extract_proxy_url_with_creds(self, request: Request) -> str | None:
        """Return the proxy URL with the userinfo added based on the
        Proxy-Authorization header.

        This is useful for handlers that cannot take the proxy headers
        separately.
        """
        proxy_url, auth_header = self._extract_proxy(request)
        if proxy_url is None or auth_header is None:
            return proxy_url
        scheme, token = auth_header.split(" ", 1)
        if scheme != "Basic":
            raise ValueError(
                f"Expected Basic auth in Proxy-Authorization, got {scheme}"
            )
        user, password = (
            base64.b64decode(token).decode(self._proxy_auth_encoding).split(":", 1)
        )
        parts = urlsplit(proxy_url)
        netloc = f"{quote(user)}:{quote(password)}@{parts.netloc}"
        return parts._replace(netloc=netloc).geturl()
