"""``httpx``-based HTTP(S) download handler. Currently not recommended for production use."""

from __future__ import annotations

import ipaddress
import logging
import ssl
from contextlib import asynccontextmanager
from socket import gaierror
from typing import TYPE_CHECKING, ClassVar, TypeAlias

from scrapy.exceptions import (
    CannotResolveHostError,
    DownloadConnectionRefusedError,
    DownloadFailedError,
    DownloadTimeoutError,
    NotConfigured,
    ResponseHeadersTooLargeError,
    UnsupportedURLSchemeError,
)
from scrapy.http import Headers
from scrapy.utils._download_handlers import NullCookieJar, get_proxy_headers
from scrapy.utils._ssl import (
    _log_sslobj_debug_info,
    _make_insecure_ssl_ctx,
    _make_ssl_context,
)
from scrapy.utils.python import _iter_exc_causes

from ._base_streaming import BaseStreamingDownloadHandler, _BaseResponseArgs

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from httpcore2 import AsyncNetworkStream

    from scrapy import Request
    from scrapy.crawler import Crawler


logger = logging.getLogger(__name__)

# a proxy URL and the headers to send to that proxy
_ProxyKey: TypeAlias = tuple[str, tuple[tuple[str, str], ...]]

HAS_SOCKS = HAS_HTTP2 = False

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]
else:
    # a small hack to avoid importing these optional extras unconditionally

    DOWNLOAD_FAILED_EXCEPTIONS: tuple[type[BaseException], ...] = (
        httpx.RequestError,
        httpx.InvalidURL,
    )

    try:
        import h2.exceptions

        HAS_HTTP2 = True
        DOWNLOAD_FAILED_EXCEPTIONS += (h2.exceptions.InvalidBodyLengthError,)
    except ImportError:  # pragma: no cover
        pass

    try:
        import socksio.exceptions

        HAS_SOCKS = True
        DOWNLOAD_FAILED_EXCEPTIONS += (socksio.exceptions.ProtocolError,)
    except ImportError:  # pragma: no cover
        pass


def _is_headers_too_large_exception(exc: BaseException) -> bool:
    """Return whether *exc* was caused by response headers exceeding the limit
    of the underlying HTTP client, which httpx does not let us configure and
    reports as a generic protocol error."""
    for cause in _iter_exc_causes(exc):
        # h11 reports it as a protocol error hinting at the 431 status, which
        # it uses for nothing else.
        if getattr(cause, "error_status_hint", None) == 431:
            return True
        # h2 reports it as a symptom of an HPACK bomb, which is what exceeding
        # SETTINGS_MAX_HEADER_LIST_SIZE looks like from its point of view.
        if HAS_HTTP2 and isinstance(cause, h2.exceptions.DenialOfServiceError):
            return True
    return False


if TYPE_CHECKING:
    _Base = BaseStreamingDownloadHandler[httpx.Response]
else:
    _Base = BaseStreamingDownloadHandler


class HttpxDownloadHandler(_Base):
    experimental: ClassVar[bool] = True

    def __init__(self, crawler: Crawler):
        super().__init__(crawler)
        self._verify_certificates: bool = crawler.settings.getbool(
            "DOWNLOAD_VERIFY_CERTIFICATES"
        )
        self._verify_proxy_certificates: bool = crawler.settings.getbool(
            "DOWNLOAD_PROXY_VERIFY_CERTIFICATES"
        )
        self._enable_h2: bool = crawler.settings.getbool("HTTPX_HTTP2_ENABLED")
        if self._enable_h2 and not HAS_HTTP2:  # pragma: no cover
            raise NotConfigured(
                f"HTTP/2 support in {type(self).__name__} requires the 'httpx2[http2]' extra to be installed."
            )
        self._ssl_context: ssl.SSLContext = _make_ssl_context(crawler.settings)
        self._bind_host: str | None = self._get_bind_address_host()
        self._limits: httpx.Limits = httpx.Limits(
            # hard limit on simultaneous connections (None for no limit, which
            # is what a CONCURRENT_CONNECTIONS_PER_HANDLER of 0 means)
            max_connections=self._pool_size_total or None,
            # total number of idle connections in the pool (extra ones are
            # closed); keeping none of them is how keepalive gets disabled,
            # since expiry alone is subject to the resolution of the clock
            max_keepalive_connections=(
                (self._pool_size_total or None) if self._keepalive_timeout else 0
            ),
            keepalive_expiry=self._keepalive_timeout,
        )

        self._default_client: httpx.AsyncClient = self._make_client()
        # httpx2 doesn't support per-request proxies: https://github.com/pydantic/httpx2/issues/818,
        # so we keep a pool of clients per proxy URL and set of proxy headers.
        # LRU eviction can be added here if needed.
        self._proxy_clients: dict[_ProxyKey, httpx.AsyncClient] = {}

    @staticmethod
    def _check_deps_installed() -> None:
        if httpx is None:  # pragma: no cover
            raise NotConfigured(
                "HttpxDownloadHandler requires the httpx2 library to be installed."
            )

    def _make_client(
        self,
        proxy_url: str | None = None,
        proxy_headers: tuple[tuple[str, str], ...] = (),
    ) -> httpx.AsyncClient:
        if proxy_url:
            if proxy_url.startswith("https:") and not self._verify_proxy_certificates:
                proxy_ssl_context = _make_insecure_ssl_ctx()
            else:
                proxy_ssl_context = None
            if proxy_headers and proxy_url.startswith("socks"):
                logger.warning(
                    f"Ignoring the proxy_headers request metadata key for "
                    f"{proxy_url}, as the SOCKS protocol has no headers."
                )
                proxy_headers = ()
            proxy = httpx.Proxy(
                proxy_url,
                ssl_context=proxy_ssl_context,
                headers=list(proxy_headers),
            )
        else:
            proxy = None

        client = httpx.AsyncClient(
            cookies=NullCookieJar(),
            transport=httpx.AsyncHTTPTransport(
                verify=self._ssl_context,
                local_address=self._bind_host,
                http2=self._enable_h2,
                limits=self._limits,
                trust_env=False,
                proxy=proxy,
            ),
        )
        # https://github.com/pydantic/httpx2/issues/368
        for header_name in ("accept", "accept-encoding", "user-agent"):
            client.headers.pop(header_name, None)
        return client

    def _get_client(
        self,
        proxy_url: str | None,
        proxy_headers: tuple[tuple[str, str], ...] = (),
    ) -> httpx.AsyncClient:
        if proxy_url is None:
            return self._default_client
        key = (proxy_url, proxy_headers)
        if cached := self._proxy_clients.get(key):
            return cached
        client = self._make_client(proxy_url, proxy_headers)
        self._proxy_clients[key] = client
        return client

    @asynccontextmanager
    async def _make_request(
        self,
        request: Request,
        timeout: float,  # noqa: ASYNC109
    ) -> AsyncIterator[httpx.Response]:
        proxy = self._extract_proxy_url_with_creds(request)
        if proxy and proxy.startswith("socks") and not HAS_SOCKS:  # pragma: no cover
            raise ValueError(
                f"SOCKS proxy support in {type(self).__name__} requires the 'httpx2[socks]' extra to be installed."
            )
        client = self._get_client(proxy, get_proxy_headers(request))
        # httpx sends bytes as they are but encodes str values as ASCII.
        headers = self._request_headers(request).raw

        try:
            async with client.stream(
                request.method,
                request.url,
                content=request.body,
                headers=headers,
                timeout=timeout,
            ) as response:
                yield response
        except httpx.TimeoutException as e:  # pragma: no cover
            # this can only fire with a low-res loop clock, as the timer starts
            # later than the BaseStreamingDownloadHandler one
            raise DownloadTimeoutError(
                f"Getting {request.url} took longer than {timeout} seconds."
            ) from e
        except httpx.UnsupportedProtocol as e:
            raise UnsupportedURLSchemeError(str(e)) from e
        except httpx.ConnectError as e:
            if any(isinstance(c, gaierror) for c in _iter_exc_causes(e)):
                raise CannotResolveHostError(str(e)) from e
            raise DownloadConnectionRefusedError(str(e)) from e
        except httpx.ProxyError as e:
            raise DownloadConnectionRefusedError(str(e)) from e
        except DOWNLOAD_FAILED_EXCEPTIONS as e:
            if _is_headers_too_large_exception(e):
                raise ResponseHeadersTooLargeError(
                    f"Received response headers larger than the limit of the "
                    f"HTTP client while requesting {request.url}: {e}"
                ) from e
            raise DownloadFailedError(str(e)) from e

    @staticmethod
    def _extract_headers(response: httpx.Response) -> Headers:
        return Headers(response.headers.raw)

    @staticmethod
    def _build_base_response_args(
        response: httpx.Response,
        request: Request,
        headers: Headers,
    ) -> _BaseResponseArgs:
        network_stream: AsyncNetworkStream = response.extensions["network_stream"]
        server_addr = network_stream.get_extra_info("server_addr")
        ip_address = ipaddress.ip_address(server_addr[0])
        ssl_object = network_stream.get_extra_info("ssl_object")
        if isinstance(ssl_object, ssl.SSLObject):
            cert = ssl_object.getpeercert(binary_form=True)
        else:
            cert = None
        return {
            "status": response.status_code,
            "url": request.url,
            "headers": headers,
            "certificate": cert,
            "ip_address": ip_address,
            "protocol": response.http_version,
        }

    @staticmethod
    def _iter_body_chunks(response: httpx.Response) -> AsyncIterator[bytes]:
        return response.aiter_raw()

    @staticmethod
    def _is_dataloss_exception(exc: Exception) -> bool:
        if HAS_HTTP2 and isinstance(exc, h2.exceptions.InvalidBodyLengthError):
            return True
        return isinstance(
            exc, httpx.RemoteProtocolError
        ) and "peer closed connection without sending complete message body" in str(exc)

    @staticmethod
    def _is_timeout_exception(exc: Exception) -> bool:
        return isinstance(exc, httpx.ReadTimeout)

    def _log_tls_info(self, response: httpx.Response, request: Request) -> None:
        network_stream: AsyncNetworkStream = response.extensions["network_stream"]
        extra_ssl_object = network_stream.get_extra_info("ssl_object")
        if isinstance(extra_ssl_object, ssl.SSLObject):  # pragma: no branch
            _log_sslobj_debug_info(extra_ssl_object)

    async def close(self) -> None:
        await self._default_client.aclose()
        for client in self._proxy_clients.values():
            await client.aclose()
