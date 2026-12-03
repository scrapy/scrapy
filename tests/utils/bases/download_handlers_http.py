from __future__ import annotations

import gzip
import json
import logging
import os
import re
import socket
import sys
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from http import HTTPStatus
from ipaddress import IPv4Address
from typing import TYPE_CHECKING, Any, ClassVar, Literal
from urllib.parse import urlparse

import aiodns
import pytest
from cryptography.x509 import load_der_x509_certificate
from twisted.internet.defer import DeferredList
from twisted.internet.ssl import Certificate
from twisted.python.failure import Failure

from scrapy.exceptions import (
    CannotResolveHostError,
    DownloadCancelledError,
    DownloadConnectionRefusedError,
    DownloadFailedError,
    DownloadTimeoutError,
    ResponseDataLossError,
    ResponseHeadersTooLargeError,
    ScrapyDeprecationWarning,
    StopDownload,
    UnsupportedURLSchemeError,
)
from scrapy.http import (
    BodyFileResponse,
    Headers,
    HtmlResponse,
    Request,
    Response,
    TextResponse,
)
from scrapy.utils._deps_compat import TWISTED_TLS_LIMITS_OFFBY1
from scrapy.utils.defer import deferred_from_coro, maybe_deferred_to_future
from scrapy.utils.misc import build_from_crawler
from scrapy.utils.reactor import is_reactor_installed
from scrapy.utils.spider import DefaultSpider
from scrapy.utils.test import get_crawler
from tests import IDNA_REJECTED_HOSTNAMES, NON_EXISTING_RESOLVABLE
from tests.mockserver.mitm_proxy import wrong_credentials
from tests.mockserver.proxy_echo import ProxyEchoMockServer
from tests.mockserver.proxy_stalling import StallingProxy
from tests.mockserver.raw_http import RawHttpServer
from tests.mockserver.simple_https import SimpleMockServer
from tests.mockserver.utils import _free_port
from tests.spiders import (
    BytesReceivedCallbackSpider,
    BytesReceivedErrbackSpider,
    HeadersReceivedCallbackSpider,
    HeadersReceivedErrbackSpider,
    SimpleSpider,
    SingleRequestSpider,
)
from tests.utils import ipv6_loopback_available
from tests.utils.decorators import coroutine_test

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator
    from pathlib import Path

    from scrapy.core.downloader.handlers import DownloadHandlerProtocol
    from tests.mockserver.http import MockServer


# Value that the tests set DOWNLOAD_HEADERS_MAXSIZE to for handlers that honor
# it, so that they do not depend on its default value and stay reasonably fast.
CONFIGURED_HEADERS_MAXSIZE = 64 * 1024

BadHeaderHandling = Literal["skip-bad", "skip-rest", "fail"]
NonUtf8RequestHeaderHandling = Literal["send", "replace"]
HeaderNameCase = Literal["as-is", "canonical"]


class TestHttpBase(ABC):
    is_secure: bool = False
    http2: bool = False
    # whether the handler supports per-request bindaddress
    handler_supports_bindaddress_meta: bool = True
    handler_supports_body_file: bool = True
    # whether the handler can return the body received so far, instead of
    # erroring out, when a request times out mid-response
    handler_supports_partial_response_on_timeout: bool = False
    # whether the handler sends a request Content-Length header as is, instead
    # of building its own (https://github.com/scrapy/scrapy/issues/4919)
    handler_supports_custom_content_length: bool = True
    # whether the handler can request hostnames that the idna package rejects
    # (see IDNA_REJECTED_HOSTNAMES)
    handler_supports_idna_rejected_hostnames: bool = True
    # What the handler does with a request header value that is not valid
    # UTF-8:
    # "send": the value is sent as it is;
    # "replace": the invalid bytes are replaced with U+FFFD, with a warning.
    handler_non_utf8_request_header_handling: NonUtf8RequestHeaderHandling = "send"
    # What the handler does with a bad response header line, e.g. one with no
    # colon in it:
    # "skip-bad": the bad line is skipped and the header lines that follow it
    #         are still parsed, which is what web browsers do;
    # "skip-rest": the bad line is skipped along with the header lines that
    #         follow it;
    # "fail": the response cannot be downloaded at all.
    handler_bad_header_handling: BadHeaderHandling = "skip-bad"
    # How the handler writes request header names over HTTP/1.1, compared to
    # their spelling in Request.headers:
    # "as-is": unchanged;
    # "canonical": in the canonical form of Twisted's Headers, e.g. "X-Api-Key"
    #         for "x-API-key" and "DNT" for "dnt".
    handler_request_header_name_case: HeaderNameCase = "as-is"
    # How the handler spells response header names in Response.headers,
    # compared to their spelling on the wire, with the same options as above.
    handler_response_header_name_case: HeaderNameCase = "as-is"
    # default headers added by the underlying library that cannot be suppressed
    always_present_req_headers: ClassVar[frozenset[str]] = frozenset()
    default_handler_settings: ClassVar[dict[str, Any]] = {}
    # Limit that the underlying HTTP client applies to the size of a single
    # response header line, on top of headers_maxsize. 0 means that only
    # headers_maxsize applies, which is what web browsers do.
    header_line_maxsize: int = 0
    # Limit that applies to the size of the response head as a whole: None if
    # the handler honors DOWNLOAD_HEADERS_MAXSIZE and DOWNLOAD_HEADERS_WARNSIZE,
    # 0 if its HTTP client applies no limit at all, or else the hard-coded limit
    # of that client.
    headers_maxsize: int | None = None

    @property
    @abstractmethod
    def download_handler_cls(self) -> type[DownloadHandlerProtocol]:
        raise NotImplementedError

    @asynccontextmanager
    async def get_dh(
        self, settings_dict: dict[str, Any] | None = None
    ) -> AsyncGenerator[DownloadHandlerProtocol]:
        settings_dict = {
            **self.default_handler_settings,
            **(settings_dict or {}),
        }
        crawler = get_crawler(DefaultSpider, settings_dict)
        crawler.spider = crawler._create_spider()
        dh = build_from_crawler(self.download_handler_cls, crawler)
        try:
            yield dh
        finally:
            await dh.close()

    async def _connection_ids(
        self, urls: list[str], settings_dict: dict[str, Any]
    ) -> set[str]:
        """Request *urls* one after another and return the identifiers of the
        connections that the server used to serve them."""
        async with self.get_dh(settings_dict) as dh:
            responses = [await dh.download_request(Request(url)) for url in urls]
        return {response.text for response in responses}

    @staticmethod
    def _other_host(url: str) -> str:
        """Return *url* pointing at the same server through a different name,
        so that its connection cannot be reused."""
        return url.replace("127.0.0.1", "localhost")

    @coroutine_test
    async def test_keepalive(self, mockserver: MockServer) -> None:
        url = mockserver.url("/connection-id", is_secure=self.is_secure)
        assert len(await self._connection_ids([url, url], {})) == 1

    @coroutine_test
    async def test_no_keepalive(self, mockserver: MockServer) -> None:
        url = mockserver.url("/connection-id", is_secure=self.is_secure)
        settings_dict = {"CONNECTION_KEEPALIVE_TIMEOUT": 0}
        assert len(await self._connection_ids([url, url], settings_dict)) == 2

    @coroutine_test
    async def test_connection_limit(self, mockserver: MockServer) -> None:
        url = mockserver.url("/connection-id", is_secure=self.is_secure)
        urls = [url, self._other_host(url)] * 2

        assert len(await self._connection_ids(urls, {})) == 2

        settings_dict = {"CONCURRENT_CONNECTIONS_PER_HANDLER": 1}
        assert len(await self._connection_ids(urls, settings_dict)) == 4

        settings_dict = {"CONCURRENT_CONNECTIONS_PER_HANDLER": 0}
        assert len(await self._connection_ids(urls, settings_dict)) == 2

    @coroutine_test
    async def test_connection_limit_spares_connections_in_use(
        self, mockserver: MockServer
    ) -> None:
        url = mockserver.url("/connection-id", is_secure=self.is_secure)
        slow_url = mockserver.url("/connection-id?delay=0.5", is_secure=self.is_secure)
        other_url = self._other_host(url)
        async with self.get_dh({"CONCURRENT_CONNECTIONS_PER_HANDLER": 1}) as dh:
            first = await dh.download_request(Request(url))
            results = await maybe_deferred_to_future(
                DeferredList(
                    [
                        deferred_from_coro(dh.download_request(Request(slow_url))),
                        deferred_from_coro(dh.download_request(Request(other_url))),
                    ],
                    fireOnOneErrback=True,
                )
            )
        ids = {response.text for _, response in results}
        # the connection serving the slow request was kept even though the
        # request to the other host had to exceed the limit to get one
        assert first.text in ids
        assert len(ids) == 2

    @coroutine_test
    async def test_connection_limit_with_several_connections_per_host(
        self, mockserver: MockServer
    ) -> None:
        if self.http2:
            pytest.skip("HTTP/2 uses a single connection per host")
        url = mockserver.url("/connection-id", is_secure=self.is_secure)
        slow_url = mockserver.url("/connection-id?delay=0.5", is_secure=self.is_secure)
        other_url = self._other_host(url)
        async with self.get_dh({"CONCURRENT_CONNECTIONS_PER_HANDLER": 2}) as dh:
            results = await maybe_deferred_to_future(
                DeferredList(
                    [
                        deferred_from_coro(dh.download_request(Request(slow_url)))
                        for _ in range(2)
                    ],
                    fireOnOneErrback=True,
                )
            )
            ids = {response.text for _, response in results}
            assert len(ids) == 2
            # only one of the two connections to the host makes room for the
            # connection to the other host, so the other one stays reusable
            await dh.download_request(Request(other_url))
            reused = await dh.download_request(Request(url))
        assert reused.text in ids

    @coroutine_test
    async def test_unsupported_scheme(self) -> None:
        request = Request("unsupp://unsupported.scheme")
        async with self.get_dh() as download_handler:
            with pytest.raises(UnsupportedURLSchemeError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"

    @pytest.mark.skipif(
        not ipv6_loopback_available(), reason="IPv6 loopback is not available"
    )
    @coroutine_test
    async def test_download_ipv6_literal(self, mockserver_ipv6: MockServer) -> None:
        """Download from a URL whose host is an IPv6 address literal."""
        request = Request(mockserver_ipv6.url("/text", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"

    @coroutine_test
    async def test_download_head(self, mockserver: MockServer) -> None:
        request = Request(
            mockserver.url("/text", is_secure=self.is_secure), method="HEAD"
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b""

    @coroutine_test
    async def test_download_concurrent(self, mockserver: MockServer) -> None:
        """Requests started before a connection to the server is available are
        sent once it is."""
        url = mockserver.url("/text", is_secure=self.is_secure)
        async with self.get_dh() as download_handler:
            results = await maybe_deferred_to_future(
                DeferredList(
                    [
                        deferred_from_coro(
                            download_handler.download_request(Request(url))
                        )
                        for _ in range(2)
                    ],
                    fireOnOneErrback=True,
                )
            )
        assert [response.body for _, response in results] == [b"Works", b"Works"]

    @pytest.mark.parametrize(
        "http_status",
        [
            pytest.param(http_status, id=f"status={http_status.value}")
            for http_status in HTTPStatus
            if http_status.value == 200 or http_status.value // 100 in (4, 5)
        ],
    )
    @coroutine_test
    async def test_download_has_correct_http_status_code(
        self, mockserver: MockServer, http_status: HTTPStatus
    ) -> None:
        request = Request(
            mockserver.url(f"/status?n={http_status.value}", is_secure=self.is_secure)
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == http_status.value

    @coroutine_test
    async def test_server_receives_correct_request_headers(
        self, mockserver: MockServer
    ) -> None:
        request_headers = {
            # common request headers
            "Accept": "text/html",
            "Accept-Charset": "utf-8",
            "Accept-Datetime": "Thu, 31 May 2007 20:35:00 GMT",
            "Accept-Encoding": "gzip, deflate",
            # custom headers
            "X-Custom-Header": "Custom Value",
        }

        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure),
            headers=request_headers,
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == HTTPStatus.OK
        body = json.loads(response.body.decode())
        assert "headers" in body
        for header_name, header_value in request_headers.items():
            assert header_name in body["headers"]
            assert body["headers"][header_name] == [header_value]

    @coroutine_test
    async def test_request_header_none(self, mockserver: MockServer) -> None:
        """Adding a header with None as the value should not send that header."""
        request_headers = {
            "Cookie": None,
            "X-Custom-Header": None,
        }
        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure),
            headers=request_headers,
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == HTTPStatus.OK
        body = json.loads(response.body.decode())
        assert "headers" in body
        for header_name in request_headers:
            assert header_name not in body["headers"]

    @pytest.mark.parametrize(
        "request_headers",
        [
            {"X-Custom-Header": ["foo", "bar"]},
            [("X-Custom-Header", "foo"), ("X-Custom-Header", "bar")],
        ],
    )
    @coroutine_test
    async def test_request_header_duplicate(
        self, mockserver: MockServer, request_headers: Any
    ) -> None:
        """All values for a header should be sent."""
        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure),
            headers=request_headers,
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == HTTPStatus.OK
        body = json.loads(response.body.decode())
        assert "headers" in body
        assert body["headers"]["X-Custom-Header"] == ["foo", "bar"]

    @coroutine_test
    async def test_request_header_utf8(self, mockserver: MockServer) -> None:
        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure),
            headers={"X-Custom-Header": "café"},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == HTTPStatus.OK
        body = json.loads(response.body.decode())
        assert body["headers"]["X-Custom-Header"] == ["café"]

    @coroutine_test
    async def test_request_header_non_utf8(
        self, caplog: pytest.LogCaptureFixture, mockserver: MockServer
    ) -> None:
        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure),
            headers={"X-Custom-Header": b"caf\xe9"},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == HTTPStatus.OK
        body = json.loads(response.body.decode())
        # the mockserver decodes invalid UTF-8 with surrogateescape
        received = [
            value.encode("utf-8", "surrogateescape")
            for value in body["headers"]["X-Custom-Header"]
        ]
        replaced = self.handler_non_utf8_request_header_handling == "replace"
        assert received == [b"caf\xef\xbf\xbd" if replaced else b"caf\xe9"]
        assert ("is not valid UTF-8" in caplog.text) == replaced

    @coroutine_test
    async def test_request_header_name_case(self) -> None:
        if self.is_secure:
            pytest.skip("RawHttpServer only supports plain HTTP")
        with RawHttpServer() as server:
            request = Request(server.url, headers={"x-API-key": "a", "dnt": "1"})
            async with self.get_dh() as download_handler:
                await download_handler.download_request(request)
        sent = sorted(
            name
            for name in server.request_header_names()
            if name.lower() in {b"x-api-key", b"dnt"}
        )
        expected = {
            "as-is": [b"dnt", b"x-API-key"],
            "canonical": [b"DNT", b"X-Api-Key"],
        }
        assert sent == expected[self.handler_request_header_name_case]

    @coroutine_test
    async def test_response_header_name_case(self) -> None:
        if self.is_secure:
            pytest.skip("RawHttpServer only supports plain HTTP")
        response_headers = [
            (b"x-custom-HEADER", b"a"),
            (b"etag", b'"b"'),
            (b"X-Custom-Header", b"c"),
        ]
        with RawHttpServer(response_headers) as server:
            async with self.get_dh() as download_handler:
                response = await download_handler.download_request(Request(server.url))
        received = sorted(
            name
            for name in response.headers
            if name.lower() in {b"x-custom-header", b"etag"}
        )
        expected = {
            # differently-cased names are stored with the first spelling
            "as-is": [b"etag", b"x-custom-HEADER"],
            "canonical": [b"ETag", b"X-Custom-Header"],
        }
        assert received == expected[self.handler_response_header_name_case]
        assert response.headers.getlist("X-Custom-Header") == [b"a", b"c"]

    @coroutine_test
    async def test_server_receives_no_extra_headers(
        self, mockserver: MockServer
    ) -> None:
        """Test that the handler doesn't add headers to the request."""
        request = Request(mockserver.url("/echo", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == HTTPStatus.OK
        body = json.loads(response.body.decode())
        assert "headers" in body
        received_headers = set(body["headers"].keys())
        allowed_headers = {
            "Connection",
            "Content-Length",
            "Host",
        } | self.always_present_req_headers
        extra_headers = received_headers - allowed_headers
        assert not extra_headers, body["headers"]

    async def _sent_header_names(
        self,
        headers: list[tuple[str, str | None]],
        settings_dict: dict[str, Any] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> list[bytes]:
        """Return the names of *headers* as the server received them, in the
        order it received them."""
        if self.is_secure:
            pytest.skip("RawHttpServer only supports plain HTTP")
        wanted = {name.lower().encode() for name, _ in headers}
        with RawHttpServer() as server:
            request = Request(server.url, headers=headers, meta=meta)
            async with self.get_dh(settings_dict) as download_handler:
                await download_handler.download_request(request)
        return [
            name for name in server.request_header_names() if name.lower() in wanted
        ]

    @coroutine_test
    async def test_wire_header_order_setting(self) -> None:
        names = await self._sent_header_names(
            [("X-A", "1"), ("X-B", "2"), ("X-C", "3")],
            settings_dict={"REQUEST_HEADER_ORDER": ["x-c", "X-A"]},
        )
        assert names == [b"X-C", b"X-A", b"X-B"]

    @coroutine_test
    async def test_wire_header_order_meta(self) -> None:
        names = await self._sent_header_names(
            [("X-A", "1"), ("X-B", "2"), ("X-C", "3")],
            settings_dict={"REQUEST_HEADER_ORDER": ["X-C"]},
            meta={"header_order": ["X-B"]},
        )
        assert names == [b"X-B", b"X-A", b"X-C"]

    @coroutine_test
    async def test_wire_header_order_meta_empty(self) -> None:
        names = await self._sent_header_names(
            [("X-A", "1"), ("X-B", "2"), ("X-C", "3")],
            settings_dict={"REQUEST_HEADER_ORDER": ["X-C"]},
            meta={"header_order": []},
        )
        assert names == [b"X-A", b"X-B", b"X-C"]

    @coroutine_test
    async def test_wire_header_order_none(self) -> None:
        names = await self._sent_header_names(
            [("X-A", "1"), ("X-B", None), ("X-C", "3")],
            settings_dict={"REQUEST_HEADER_ORDER": ["X-B", "X-C"]},
        )
        assert names == [b"X-C", b"X-A"]

    @coroutine_test
    async def test_server_receives_correct_request_body(
        self, mockserver: MockServer
    ) -> None:
        request_body = {
            "message": "It works!",
        }
        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure),
            body=json.dumps(request_body),
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == HTTPStatus.OK
        body = json.loads(response.body.decode())
        assert json.loads(body["body"]) == request_body

    @coroutine_test
    async def test_download_response_header_non_utf8(
        self, mockserver: MockServer
    ) -> None:
        value = b"caf\xe9"
        request = Request(
            mockserver.url("/response-headers", is_secure=self.is_secure),
            headers={"content-type": "application/json"},
            body=json.dumps(
                {"X-Custom-Header": value.decode("utf-8", "surrogateescape")}
            ),
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert response.headers.getlist("X-Custom-Header") == [value]

    @coroutine_test
    async def test_download_has_correct_response_headers(
        self, mockserver: MockServer
    ) -> None:
        # these headers will be set on the response in the resource and returned
        response_headers = {
            # common response headers
            "Access-Control-Allow-Origin": "*",
            "Allow": "Get, Head",
            "Age": "12",
            "Cache-Control": "max-age=3600",
            "Content-Encoding": "gzip",
            "Content-MD5": "Q2hlY2sgSW50ZWdyaXR5IQ==",
            "Content-Type": "text/html; charset=utf-8",
            "Date": "Tue, 15 Nov 1994 08:12:31 GMT",
            "Pragma": "no-cache",
            "Retry-After": "120",
            "Set-Cookie": "CookieName=CookieValue; Max-Age=3600; Version=1",
            "WWW-Authenticate": "Basic",
            # custom headers
            "X-Custom-Header": "Custom Header Value",
        }

        request = Request(
            mockserver.url("/response-headers", is_secure=self.is_secure),
            headers={"content-type": "application/json"},
            body=json.dumps(response_headers),
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        for header_name, header_value in response_headers.items():
            assert header_name in response.headers, (
                f"Response was missing expected header {header_name}"
            )
            assert response.headers.getlist(header_name) == [header_value.encode()]

    @coroutine_test
    async def test_download_has_correct_response_status_and_headers(
        self, mockserver: MockServer
    ) -> None:
        request = Request(
            mockserver.url("/response-headers?n=302", is_secure=self.is_secure),
            headers={"content-type": "application/json"},
            body=json.dumps({"Set-Cookie": "status=302"}),
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 302
        assert response.headers.getlist("Set-Cookie") == [b"status=302"]

    @coroutine_test
    async def test_download_no_extra_response_headers(
        self, mockserver: MockServer
    ) -> None:
        """Test that the handler doesn't add headers to the response."""
        request = Request(
            mockserver.url("/response-headers", is_secure=self.is_secure),
            headers={"content-type": "application/json"},
            body=json.dumps({}),
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        received_headers = {key.lower() for key in response.headers}
        allowed_headers = {
            b"content-length",
            b"content-type",
            b"date",
            b"server",
        }
        extra_headers = received_headers - allowed_headers
        assert not extra_headers, response.headers

    @coroutine_test
    async def test_redirect_status(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/redirect", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 302
        assert response.headers["Location"] == b"/redirected"

    @coroutine_test
    async def test_redirect_status_head(self, mockserver: MockServer) -> None:
        request = Request(
            mockserver.url("/redirect", is_secure=self.is_secure), method="HEAD"
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 302
        assert response.headers["Location"] == b"/redirected"

    @coroutine_test
    async def test_timeout_download_from_spider_nodata_rcvd(
        self, mockserver: MockServer
    ) -> None:
        # client connects but no data is received
        meta = {"download_timeout": 0.5}
        request = Request(mockserver.url("/wait", is_secure=self.is_secure), meta=meta)
        async with self.get_dh() as download_handler:
            d = deferred_from_coro(download_handler.download_request(request))
            with pytest.raises(DownloadTimeoutError):
                await maybe_deferred_to_future(d)

    @coroutine_test
    async def test_timeout_download_from_spider_server_hangs(
        self, mockserver: MockServer
    ) -> None:
        # client connects, server send headers and some body bytes but hangs
        meta = {"download_timeout": 0.5}
        request = Request(
            mockserver.url("/hang-after-headers", is_secure=self.is_secure), meta=meta
        )
        async with self.get_dh() as download_handler:
            d = deferred_from_coro(download_handler.download_request(request))
            with pytest.raises(DownloadTimeoutError):
                await maybe_deferred_to_future(d)

    @coroutine_test
    async def test_timeout_download_from_spider_server_hangs_partial_response(
        self, mockserver: MockServer
    ) -> None:
        if not self.handler_supports_partial_response_on_timeout:
            pytest.skip("This handler doesn't support partial responses on timeout")
        # client connects, server sends headers and some body bytes but hangs;
        # with dataloss failures disabled the body received so far is
        # returned instead of raising a timeout error
        meta = {"download_timeout": 0.5, "download_fail_on_dataloss": False}
        request = Request(
            mockserver.url("/hang-after-headers", is_secure=self.is_secure), meta=meta
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert response.body == b"some bytes"
        assert response.flags == ["dataloss"]

    @coroutine_test
    async def test_timeout_download_from_spider_slow_body(
        self, mockserver: MockServer
    ) -> None:
        # the server sends body bytes well within the timeout of each other,
        # but the whole body takes longer than the timeout
        meta = {"download_timeout": 0.5}
        request = Request(
            mockserver.url("/trickle?n=20&interval=0.1", is_secure=self.is_secure),
            meta=meta,
        )
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadTimeoutError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_timeout_download_from_spider_slow_body_partial_response(
        self, mockserver: MockServer
    ) -> None:
        if not self.handler_supports_partial_response_on_timeout:
            pytest.skip("This handler doesn't support partial responses on timeout")
        meta = {"download_timeout": 0.5, "download_fail_on_dataloss": False}
        request = Request(
            mockserver.url("/trickle?n=20&interval=0.1", is_secure=self.is_secure),
            meta=meta,
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert 0 < len(response.body) < 20
        assert response.flags == ["dataloss"]

    @pytest.mark.parametrize("send_header", [True, False])
    @coroutine_test
    async def test_host_header(self, send_header: bool, mockserver: MockServer) -> None:
        host_port = f"{mockserver.host}:{mockserver.port(is_secure=self.is_secure)}"
        request = Request(
            mockserver.url("/host", is_secure=self.is_secure),
            headers={"Host": host_port} if send_header else {},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == host_port.encode()
        if send_header:
            assert request.headers.get("Host") == host_port.encode()
        else:
            assert not request.headers

    @coroutine_test
    async def test_host_header_none(self, mockserver: MockServer) -> None:
        """Suppressing the Host header keeps the one that the handler
        generates."""
        host_port = f"{mockserver.host}:{mockserver.port(is_secure=self.is_secure)}"
        request = Request(
            mockserver.url("/host", is_secure=self.is_secure),
            headers={"Host": None},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == host_port.encode()

    @pytest.fixture
    def resolve_to_loopback(self, monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
        """Resolve every hostname to 127.0.0.1 for the duration of a test."""
        real_getaddrinfo = socket.getaddrinfo

        def getaddrinfo(host, port, *args, **kwargs):
            return real_getaddrinfo("127.0.0.1", port, *args, **kwargs)

        # httpx goes through anyio and asyncio, which look socket.getaddrinfo
        # up when resolving.
        monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

        real_aiodns_getaddrinfo = aiodns.DNSResolver.getaddrinfo

        def aiodns_getaddrinfo(self, host, *args, **kwargs):
            return real_aiodns_getaddrinfo(self, "127.0.0.1", *args, **kwargs)

        # aiohttp resolves through aiodns (when it is installed), which uses
        # c-ares instead of socket.getaddrinfo.
        monkeypatch.setattr(aiodns.DNSResolver, "getaddrinfo", aiodns_getaddrinfo)

        previous = None
        if is_reactor_installed():
            # Twisted resolves through a GAIResolver that bound
            # socket.getaddrinfo at import time, so it needs its own instance.
            from twisted.internet import reactor
            from twisted.internet._resolver import GAIResolver  # noqa: PLC0415

            previous = reactor.installNameResolver(
                GAIResolver(reactor, getaddrinfo=getaddrinfo)
            )
        try:
            yield
        finally:
            if previous is not None:
                reactor.installNameResolver(previous)

    @pytest.mark.parametrize("hostname", IDNA_REJECTED_HOSTNAMES)
    @coroutine_test
    async def test_idna_rejected_hostname(
        self, hostname: str, mockserver: MockServer, resolve_to_loopback: None
    ) -> None:
        """Hostnames that the idna package rejects, such as punycode emoji
        domains or domains with underscores, should still be downloadable."""
        if not self.handler_supports_idna_rejected_hostnames:
            pytest.skip("This handler cannot request IDNA-rejected hostnames")
        scheme = "https" if self.is_secure else "http"
        port = mockserver.port(is_secure=self.is_secure)
        request = Request(f"{scheme}://{hostname}:{port}/text")
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"

    @coroutine_test
    async def test_content_length_zero_bodyless_post_request_headers(
        self, mockserver: MockServer
    ) -> None:
        """Tests if "Content-Length: 0" is sent for bodyless POST requests.

        This is not strictly required by HTTP RFCs but can cause trouble
        for some web servers.
        See:
        https://github.com/scrapy/scrapy/issues/823
        https://issues.apache.org/jira/browse/TS-2902
        https://github.com/kennethreitz/requests/issues/405
        https://bugs.python.org/issue14721
        """
        request = Request(
            mockserver.url("/contentlength", is_secure=self.is_secure), method="POST"
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"0"

    @coroutine_test
    async def test_content_length_zero_bodyless_post_only_one(
        self, mockserver: MockServer
    ) -> None:
        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure), method="POST"
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        headers = Headers(json.loads(response.text)["headers"])
        contentlengths = headers.getlist("Content-Length")
        assert len(contentlengths) == 1
        assert contentlengths == [b"0"]

    @coroutine_test
    async def test_custom_content_length(self, mockserver: MockServer) -> None:
        body = b"1" * 100
        request = Request(
            mockserver.url("/echo", is_secure=self.is_secure),
            method="POST",
            body=body,
            headers={"Content-Length": str(len(body))},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        if not self.handler_supports_custom_content_length:
            # The server gets two Content-Length headers and rejects the
            # request.
            assert response.status == 400
            return
        echo = json.loads(response.text)
        assert Headers(echo["headers"]).getlist("Content-Length") == [b"100"]
        assert echo["body"] == body.decode()

    @coroutine_test
    async def test_custom_content_length_bodyless(self, mockserver: MockServer) -> None:
        request = Request(
            mockserver.url("/contentlength", is_secure=self.is_secure),
            method="POST",
            headers={"Content-Length": "0"},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        if not self.handler_supports_custom_content_length:
            assert response.status == 400
            return
        assert response.body == b"0"

    @coroutine_test
    async def test_payload(self, mockserver: MockServer) -> None:
        body = b"1" * 100  # PayloadResource requires body length to be 100
        request = Request(
            mockserver.url("/payload", is_secure=self.is_secure),
            method="POST",
            body=body,
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == body

    @coroutine_test
    async def test_response_header_content_length(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.headers[b"content-length"] == b"5"

    @pytest.mark.parametrize(
        ("filename", "body", "response_class"),
        [
            ("foo.html", b"", HtmlResponse),
            ("foo", b"<!DOCTYPE html>\n<title>.</title>", HtmlResponse),
        ],
    )
    @coroutine_test
    async def test_response_class(
        self,
        filename: str,
        body: bytes,
        response_class: type[Response],
        mockserver: MockServer,
    ) -> None:
        request = Request(
            mockserver.url(f"/{filename}", is_secure=self.is_secure), body=body
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert type(response) is response_class  # pylint: disable=unidiomatic-typecheck

    @coroutine_test
    async def test_get_duplicate_header(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/duplicate-header", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.headers.getlist(b"Set-Cookie") == [b"a=b", b"c=d"]

    @property
    def _effective_headers_maxsize(self) -> int:
        """Limit that the tests should expect the handler to apply, 0 for
        none."""
        if self.headers_maxsize is None:
            return CONFIGURED_HEADERS_MAXSIZE
        return self.headers_maxsize

    @property
    def _headers_maxsize_settings(self) -> dict[str, Any]:
        if self.headers_maxsize is None:
            return {"DOWNLOAD_HEADERS_MAXSIZE": CONFIGURED_HEADERS_MAXSIZE}
        return {}

    @coroutine_test
    async def test_get_long_header(self, mockserver: MockServer) -> None:
        """A single header larger than the 16 KiB line length limit that
        Twisted applies by default is still read. See
        https://github.com/scrapy/scrapy/issues/355."""
        size = 32 * 1024
        if self.header_line_maxsize:
            size = min(size, self.header_line_maxsize)
        request = Request(
            mockserver.url(f"/large-headers?size={size}", is_secure=self.is_secure)
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.headers[b"X-Large-0"] == b"a" * size

    @coroutine_test
    async def test_get_headers_over_maxsize_single_header(
        self, mockserver: MockServer
    ) -> None:
        if not self._effective_headers_maxsize:
            pytest.skip(f"{type(self).__name__} does not limit response head size")
        # Twice the limit, because some HTTP clients only enforce it once the
        # unparsed head exceeds it by a whole read buffer.
        size = self._effective_headers_maxsize * 2
        request = Request(
            mockserver.url(f"/large-headers?size={size}", is_secure=self.is_secure)
        )
        async with self.get_dh(self._headers_maxsize_settings) as download_handler:
            with pytest.raises(ResponseHeadersTooLargeError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_get_headers_over_maxsize_many_headers(
        self, mockserver: MockServer
    ) -> None:
        if not self._effective_headers_maxsize:
            pytest.skip(f"{type(self).__name__} does not limit response head size")
        size = 8 * 1024
        count = self._effective_headers_maxsize * 2 // size
        request = Request(
            mockserver.url(
                f"/large-headers?size={size}&count={count}", is_secure=self.is_secure
            )
        )
        async with self.get_dh(self._headers_maxsize_settings) as download_handler:
            with pytest.raises(ResponseHeadersTooLargeError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_get_headers_maxsize_disabled(self, mockserver: MockServer) -> None:
        if self.headers_maxsize is not None:
            pytest.skip(
                f"{type(self).__name__} does not support DOWNLOAD_HEADERS_MAXSIZE"
            )
        size = self._effective_headers_maxsize * 2
        request = Request(
            mockserver.url(f"/large-headers?size={size}", is_secure=self.is_secure)
        )
        async with self.get_dh({"DOWNLOAD_HEADERS_MAXSIZE": 0}) as download_handler:
            response = await download_handler.download_request(request)
        assert response.headers[b"X-Large-0"] == b"a" * size

    @coroutine_test
    async def test_get_headers_over_warnsize(
        self, mockserver: MockServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        if self.headers_maxsize is not None:
            pytest.skip(
                f"{type(self).__name__} does not support DOWNLOAD_HEADERS_WARNSIZE"
            )
        size = 32 * 1024
        request = Request(
            mockserver.url(f"/large-headers?size={size}", is_secure=self.is_secure)
        )
        settings = {"DOWNLOAD_HEADERS_WARNSIZE": size // 2}
        with caplog.at_level(logging.WARNING):
            async with self.get_dh(settings) as download_handler:
                response = await download_handler.download_request(request)
        assert response.headers[b"X-Large-0"] == b"a" * size
        assert "download headers warn size" in caplog.text

    @coroutine_test
    async def test_get_headers_warnsize_disabled(
        self, mockserver: MockServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        if self.headers_maxsize is not None:
            pytest.skip(
                f"{type(self).__name__} does not support DOWNLOAD_HEADERS_WARNSIZE"
            )
        size = 32 * 1024
        request = Request(
            mockserver.url(f"/large-headers?size={size}", is_secure=self.is_secure)
        )
        settings = {"DOWNLOAD_HEADERS_WARNSIZE": 0}
        with caplog.at_level(logging.WARNING):
            async with self.get_dh(settings) as download_handler:
                response = await download_handler.download_request(request)
        assert response.headers[b"X-Large-0"] == b"a" * size
        assert "download headers warn size" not in caplog.text

    @coroutine_test
    async def test_download_is_not_automatically_gzip_decoded(
        self, mockserver: MockServer
    ) -> None:
        """Test download handler does not automatically decode content using the scheme provided in Content-Encoding header"""

        data = "compress-me"

        # send a request to mock resource that gzip encodes the "data" url parameter
        request = Request(
            mockserver.url(f"/compress?data={data}", is_secure=self.is_secure),
            headers={
                "accept-encoding": "gzip",
            },
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)

        assert response.status == 200

        # check that the Content-Encoding header is gzip
        content_encoding = response.headers[b"Content-Encoding"]
        assert content_encoding == b"gzip"

        # check that the response is still encoded
        # by checking for the magic number that is always included at the start of a gzip encoding
        # see https://datatracker.ietf.org/doc/html/rfc1952#page-5 section 2.3.1
        GZIP_MAGIC = b"\x1f\x8b"
        assert response.body[:2] == GZIP_MAGIC, "Response body was not in gzip format"

        # check that a gzip decoding matches the data sent in the request
        expected_decoding = bytes(data, encoding="utf-8")
        assert gzip.decompress(response.body) == expected_decoding

    @coroutine_test
    async def test_no_cookie_processing_or_persistence(
        self, mockserver: MockServer
    ) -> None:
        cookie_name = "foo"
        cookie_value = "bar"

        # check that cookies are not modified
        request = Request(
            mockserver.url(
                f"/set-cookie?{cookie_name}={cookie_value}", is_secure=self.is_secure
            )
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
            assert response.status == 200
            set_cookie = response.headers.get(b"Set-Cookie")
            assert set_cookie == f"{cookie_name}={cookie_value}".encode()

            # check that cookies are not sent in the next request
            request = Request(mockserver.url("/echo", is_secure=self.is_secure))
            response = await download_handler.download_request(request)
            assert response.status == 200
            headers = Headers(json.loads(response.text)["headers"])
            assert "Cookie" not in headers
            assert "cookie" not in headers

    @coroutine_test
    async def test_download_latency(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            await download_handler.download_request(request)
        assert "download_latency" in request.meta
        latency = request.meta["download_latency"]
        if sys.version_info < (3, 13) and sys.platform == "win32":
            # time.monotonic() resolution is too low here:
            # https://docs.python.org/3/whatsnew/3.13.html#time
            assert latency >= 0
        else:
            assert latency > 0

    @coroutine_test
    async def test_response_class_choosing_request(
        self, mockserver: MockServer
    ) -> None:
        """Tests choosing of correct response type
        in case of Content-Type is empty but body contains text.
        """
        body = b"Some plain text\ndata with tabs\t and null bytes\0"
        request = Request(
            mockserver.url("/nocontenttype", is_secure=self.is_secure), body=body
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert type(response) is TextResponse  # pylint: disable=unidiomatic-typecheck

    @coroutine_test
    async def test_download_without_maxsize_limit(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh({"DOWNLOAD_MAXSIZE": 0}) as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"

    @coroutine_test
    async def test_download_with_maxsize(
        self, caplog: pytest.LogCaptureFixture, mockserver: MockServer
    ) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))

        # 5 is minimal size for this request and the limit is only counted on
        # response body. (regardless of headers)
        async with self.get_dh({"DOWNLOAD_MAXSIZE": 5}) as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"

        caplog.clear()
        msg = "Expected to receive 5 bytes which is larger than download max size (4)"
        async with self.get_dh({"DOWNLOAD_MAXSIZE": 4}) as download_handler:
            with pytest.raises(DownloadCancelledError, match=re.escape(msg)):
                await download_handler.download_request(request)
        assert msg in caplog.text

    @coroutine_test
    async def test_download_with_maxsize_very_large_file(
        self, mockserver: MockServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        request = Request(mockserver.url("/largechunkedfile", is_secure=self.is_secure))
        async with self.get_dh({"DOWNLOAD_MAXSIZE": 1_500}) as download_handler:
            with pytest.raises(DownloadCancelledError):
                await download_handler.download_request(request)
        assert re.search(
            r"Received \d+ bytes which is larger than download max size \(1500\)",
            caplog.text,
        )

    @coroutine_test
    async def test_download_with_maxsize_per_req(self, mockserver: MockServer) -> None:
        meta = {"download_maxsize": 2}
        request = Request(mockserver.url("/text", is_secure=self.is_secure), meta=meta)
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadCancelledError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_with_small_maxsize_via_setting(
        self, mockserver: MockServer
    ) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh({"DOWNLOAD_MAXSIZE": 2}) as download_handler:
            with pytest.raises(DownloadCancelledError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_with_large_maxsize_via_setting(
        self, mockserver: MockServer
    ) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh({"DOWNLOAD_MAXSIZE": 100}) as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"

    @coroutine_test
    async def test_download_with_warnsize(
        self, caplog: pytest.LogCaptureFixture, mockserver: MockServer
    ) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh({"DOWNLOAD_WARNSIZE": 4}) as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"
        assert (
            "Expected to receive 5 bytes which is larger than download warn size (4)"
            in caplog.text
        )
        assert caplog.text.count("download warn size (4)") == 1

    @pytest.mark.parametrize(
        ("meta", "warns"),
        [
            pytest.param({"download_maxsize": 100}, False, id="maxsize-only"),
            pytest.param(
                {"download_maxsize": 100, "download_warnsize": 4},
                True,
                id="maxsize-and-warnsize",
            ),
        ],
    )
    @coroutine_test
    async def test_download_warnsize_with_request_maxsize(
        self,
        caplog: pytest.LogCaptureFixture,
        mockserver: MockServer,
        meta: dict[str, int],
        warns: bool,
    ) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure), meta=meta)
        async with self.get_dh({"DOWNLOAD_WARNSIZE": 4}) as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"
        assert ("download warn size (4)" in caplog.text) is warns

    @coroutine_test
    async def test_download_with_warnsize_no_content_length(
        self, caplog: pytest.LogCaptureFixture, mockserver: MockServer
    ) -> None:
        request = Request(
            mockserver.url("/delay?n=0.1", is_secure=self.is_secure),
        )
        async with self.get_dh({"DOWNLOAD_WARNSIZE": 10}) as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Response delayed for 0.100 seconds\n"
        assert (
            "Received 35 bytes which is larger than download warn size (10)"
            in caplog.text
        )

    @coroutine_test
    async def test_download_bad_header(self, mockserver: MockServer) -> None:
        if self.http2:
            pytest.skip("Header lines are specific to HTTP/1.x")
        request = Request(mockserver.url("/bad-header", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            if self.handler_bad_header_handling == "fail":
                with pytest.raises(DownloadFailedError):
                    await download_handler.download_request(request)
                return
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert response.body == b"Works"
        # the header line that precedes the bad one
        assert response.headers.get(b"Content-Type") == b"text/html"
        # the header split into two lines, also before the bad one
        folded_header = response.headers.get(b"X-Folded-Header")
        assert folded_header is not None
        # the separator between both parts depends on the handler
        assert folded_header.split() == [b"one", b"two"]
        # the header line that follows the bad one
        expected_value = (
            b"works" if self.handler_bad_header_handling == "skip-bad" else None
        )
        assert response.headers.get(b"X-After-Bad-Header") == expected_value

    @coroutine_test
    async def test_download_chunked_content(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/chunked", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"chunked content\n"

    @coroutine_test
    async def test_download_cause_data_loss(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/broken", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            with pytest.raises(ResponseDataLossError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_cause_data_loss_double_warning(
        self, caplog: pytest.LogCaptureFixture, mockserver: MockServer
    ) -> None:
        request = Request(mockserver.url("/broken", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            with pytest.raises(ResponseDataLossError):
                await download_handler.download_request(request)
            assert "Got data loss" in caplog.text
            caplog.clear()
            with pytest.raises(ResponseDataLossError):
                await download_handler.download_request(request)
            # no repeated warning
            assert "Got data loss" not in caplog.text

    @coroutine_test
    async def test_download_allow_data_loss_broken(
        self, mockserver: MockServer
    ) -> None:
        request = Request(
            mockserver.url("/broken", is_secure=self.is_secure),
            meta={"download_fail_on_dataloss": False},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.flags == ["dataloss"]
        assert response.text == "partial"

    @coroutine_test
    async def test_download_allow_data_loss_broken_chunked(
        self, mockserver: MockServer
    ) -> None:
        if self.http2:
            pytest.skip("Chunked encoding is specific to HTTP/1.1")
        request = Request(
            mockserver.url("/broken-chunked", is_secure=self.is_secure),
            meta={"download_fail_on_dataloss": False},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.flags == ["dataloss"]
        assert response.text == "chunked content\n"

    @coroutine_test
    async def test_download_allow_data_loss_via_setting(
        self, mockserver: MockServer
    ) -> None:
        request = Request(mockserver.url("/broken", is_secure=self.is_secure))
        async with self.get_dh(
            {"DOWNLOAD_FAIL_ON_DATALOSS": False}
        ) as download_handler:
            response = await download_handler.download_request(request)
        assert response.flags == ["dataloss"]

    @coroutine_test
    async def test_download_stream_reset(self, mockserver: MockServer) -> None:
        if not self.http2:
            pytest.skip("Streams are specific to HTTP/2")
        request = Request(mockserver.url("/h2-reset-stream", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadFailedError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_stream_reset_after_data(
        self, mockserver: MockServer
    ) -> None:
        """A stream reset that arrives along with the data that cancels the
        download is ignored."""
        if not self.http2:
            pytest.skip("Streams are specific to HTTP/2")
        request = Request(
            mockserver.url("/h2-data-and-reset", is_secure=self.is_secure),
            meta={"download_maxsize": 1},
        )
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadCancelledError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_goaway(self, mockserver: MockServer) -> None:
        if not self.http2:
            pytest.skip("GOAWAY frames are specific to HTTP/2")
        request = Request(mockserver.url("/h2-goaway", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadFailedError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_large_h2_frame(self, mockserver: MockServer) -> None:
        if not self.http2:
            pytest.skip("Frames are specific to HTTP/2")
        request = Request(
            mockserver.url("/h2-raw?raw=large-frame", is_secure=self.is_secure)
        )
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadFailedError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_unknown_h2_frame(self, mockserver: MockServer) -> None:
        """Frames of unknown types are ignored."""
        if not self.http2:
            pytest.skip("Frames are specific to HTTP/2")
        request = Request(
            mockserver.url("/h2-raw?raw=unknown-frame", is_secure=self.is_secure)
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"

    @coroutine_test
    async def test_download_conn_failed(self) -> None:
        # copy of TestCrawl.test_retry_conn_failed()
        scheme = "https" if self.is_secure else "http"
        request = Request(f"{scheme}://127.0.0.1:{_free_port()}/")
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadConnectionRefusedError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_conn_lost(self, mockserver: MockServer) -> None:
        # copy of TestCrawl.test_retry_conn_lost()
        request = Request(mockserver.url("/drop?abort=0", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            with pytest.raises(ResponseDataLossError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_download_conn_aborted(self, mockserver: MockServer) -> None:
        # copy of TestCrawl.test_retry_conn_aborted()
        if self.http2:
            # it may be possible to write a separate resource that does something
            # suitable on HTTP/2 without sending Content-Length
            pytest.skip(
                "On HTTP/2 this triggers a Content-Length mismatch error instead."
            )
        request = Request(mockserver.url("/drop?abort=1", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadFailedError):
                await download_handler.download_request(request)

    @pytest.mark.skipif(
        NON_EXISTING_RESOLVABLE, reason="Non-existing hosts are resolvable"
    )
    @coroutine_test
    async def test_download_dns_error(self) -> None:
        # copy of TestCrawl.test_retry_dns_error()
        scheme = "https" if self.is_secure else "http"
        request = Request(f"{scheme}://dns.resolution.invalid./")
        async with self.get_dh() as download_handler:
            with pytest.raises(CannotResolveHostError):
                await download_handler.download_request(request)

    @coroutine_test
    async def test_protocol(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/host", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.protocol == "HTTP/1.1"

    @pytest.mark.skipif(
        sys.platform == "darwin",
        reason="127.0.0.2 is not available on macOS by default",
    )
    @pytest.mark.parametrize("setting_value", [("127.0.0.2", 0), "127.0.0.2"])
    @coroutine_test
    async def test_download_bind_address_setting(
        self, mockserver: MockServer, setting_value: Any
    ) -> None:
        request = Request(mockserver.url("/client-ip", is_secure=self.is_secure))
        async with self.get_dh(
            {"DOWNLOAD_BIND_ADDRESS": setting_value}
        ) as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"127.0.0.2"

    @pytest.mark.skipif(
        sys.platform == "darwin",
        reason="127.0.0.2 is not available on macOS by default",
    )
    @pytest.mark.parametrize("meta_value", [("127.0.0.2", 0), "127.0.0.2"])
    @coroutine_test
    async def test_download_bind_address_meta(
        self, mockserver: MockServer, caplog: pytest.LogCaptureFixture, meta_value: Any
    ) -> None:
        request = Request(
            mockserver.url("/client-ip", is_secure=self.is_secure),
            meta={"bindaddress": meta_value},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        if self.handler_supports_bindaddress_meta:
            assert response.body == b"127.0.0.2"
        else:
            assert (
                "The 'bindaddress' request meta key is not supported by" in caplog.text
            )

    @pytest.mark.skipif(
        sys.platform == "darwin",
        reason="127.0.0.2 is not available on macOS by default",
    )
    @coroutine_test
    async def test_download_bind_address_meta_pool_reuse(
        self, mockserver: MockServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        # A pooled connection opened for one bindaddress must not be reused
        # for a request with a different bindaddress.
        url = mockserver.url("/client-ip", is_secure=self.is_secure)
        async with self.get_dh() as download_handler:
            response1 = await download_handler.download_request(
                Request(url, meta={"bindaddress": "127.0.0.1"})
            )
            response2 = await download_handler.download_request(
                Request(url, meta={"bindaddress": "127.0.0.2"})
            )
        if self.handler_supports_bindaddress_meta:
            assert response1.body == b"127.0.0.1"
            assert response2.body == b"127.0.0.2"
        else:
            assert (
                "The 'bindaddress' request meta key is not supported by" in caplog.text
            )

    @coroutine_test
    async def test_verbatim_url(self, mockserver: MockServer) -> None:
        # Square brackets are encoded by safe_url_string (w3lib).
        path = "/uri/items?data[0]=a"
        url = mockserver.url(path, is_secure=self.is_secure)

        # Without verbatim_url, the brackets are percent-encoded before the
        # request reaches the server.
        request = Request(url)
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"/uri/items?data%5B0%5D=a"

        # With verbatim_url=True the URL is sent to the server as-is.
        request = Request(url, meta={"verbatim_url": True})
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == path.encode()

    @coroutine_test
    async def test_body_file(self, mockserver: MockServer, tmp_path: Path) -> None:
        if not self.handler_supports_body_file:
            pytest.skip("The handler does not support body_file")
        body_file = tmp_path / "body"
        request = Request(
            mockserver.url("/text", is_secure=self.is_secure),
            meta={"body_file": body_file},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert isinstance(response, BodyFileResponse)
        assert response.body_file == body_file
        assert body_file.read_bytes() == b"Works"

    @coroutine_test
    async def test_body_file_empty_response(
        self, mockserver: MockServer, tmp_path: Path
    ) -> None:
        if not self.handler_supports_body_file:
            pytest.skip("The handler does not support body_file")
        body_file = tmp_path / "body"
        request = Request(
            mockserver.url("/text", is_secure=self.is_secure),
            method="HEAD",
            meta={"body_file": body_file},
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert isinstance(response, BodyFileResponse)
        assert body_file.read_bytes() == b""

    @coroutine_test
    async def test_body_file_maxsize(
        self, mockserver: MockServer, tmp_path: Path
    ) -> None:
        if not self.handler_supports_body_file:
            pytest.skip("The handler does not support body_file")
        body_file = tmp_path / "body"
        request = Request(
            mockserver.url("/largechunkedfile", is_secure=self.is_secure),
            meta={"body_file": body_file},
        )
        async with self.get_dh({"DOWNLOAD_MAXSIZE": 1_500}) as download_handler:
            with pytest.raises(DownloadCancelledError):
                await download_handler.download_request(request)
        assert body_file.read_bytes() == b""


class TestHttpsBase(TestHttpBase, ABC):
    is_secure = True

    tls_log_message = (
        'SSL connection certificate: issuer "CN=localhost,O=Scrapy,C=IE", '
        'subject "CN=localhost,O=Scrapy,C=IE"'
    )

    def test_download_conn_lost(self) -> None:  # type: ignore[override]
        # For some reason (maybe related to TLS shutdown flow, and maybe the
        # mockserver resource can be fixed so that this works) HTTPS clients
        # (not just Scrapy) hang on /drop?abort=0.
        pytest.skip("Unable to test on HTTPS")

    @coroutine_test
    async def test_tls_logging(
        self, mockserver: MockServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh(
            {"DOWNLOADER_CLIENT_TLS_VERBOSE_LOGGING": True}
        ) as download_handler:
            with caplog.at_level("DEBUG"):
                response = await download_handler.download_request(request)
        assert response.body == b"Works"
        assert self.tls_log_message in caplog.text

    @coroutine_test
    async def test_keylog(
        self,
        mockserver: MockServer,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        keylog_file = tmp_path / "keylog"
        monkeypatch.setenv("SSLKEYLOGFILE", str(keylog_file))
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"Works"
        # The stdlib writes a comment line at the top of the file.
        lines = [
            line
            for line in keylog_file.read_text().splitlines()
            if not line.startswith("#")
        ]
        assert lines
        assert all(len(line.split()) == 3 for line in lines)

    @coroutine_test
    async def test_keylog_unwritable(
        self,
        mockserver: MockServer,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        monkeypatch.setenv("SSLKEYLOGFILE", str(tmp_path / "missing" / "keylog"))
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        with caplog.at_level("WARNING"):
            async with self.get_dh() as download_handler:
                response = await download_handler.download_request(request)
        assert response.body == b"Works"
        assert "Cannot write TLS session keys" in caplog.text

    @coroutine_test
    async def test_verify_certs_deprecated(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        with (  # noqa: PT031
            pytest.warns(
                ScrapyDeprecationWarning,
                match="'DOWNLOADER_CLIENTCONTEXTFACTORY' setting is deprecated",
            ),
            pytest.warns(
                ScrapyDeprecationWarning,
                match="BrowserLikeContextFactory is deprecated",
            ),
        ):
            async with self.get_dh(
                {
                    "DOWNLOADER_CLIENTCONTEXTFACTORY": "scrapy.core.downloader.contextfactory.BrowserLikeContextFactory"
                }
            ) as download_handler:
                with pytest.raises(
                    (DownloadConnectionRefusedError, DownloadFailedError)
                ):
                    await download_handler.download_request(request)

    @coroutine_test
    async def test_verify_certs(self, mockserver: MockServer) -> None:
        request = Request(mockserver.url("/text", is_secure=self.is_secure))
        async with self.get_dh(
            {"DOWNLOAD_VERIFY_CERTIFICATES": True}
        ) as download_handler:
            with pytest.raises((DownloadConnectionRefusedError, DownloadFailedError)):
                await download_handler.download_request(request)


class TestSimpleHttpsBase(ABC):
    """Base class for special cases tested with just one simple request"""

    keyfile = "keys/localhost.key"
    certfile = "keys/localhost.crt"
    host = "localhost"
    cipher_string: str | None = None
    # Crawler settings for the download handler. When unset, the client is asked
    # for the same ciphers the server is restricted to.
    client_settings: dict[str, Any] | None = None

    @pytest.fixture(scope="class")
    @classmethod
    def simple_mockserver(cls) -> Generator[SimpleMockServer]:
        with SimpleMockServer(
            cls.keyfile, cls.certfile, cipher_string=cls.cipher_string
        ) as simple_mockserver:
            yield simple_mockserver

    @pytest.fixture(scope="class")
    @classmethod
    def url(cls, simple_mockserver: SimpleMockServer) -> str:
        return f"https://{cls.host}:{simple_mockserver.port(is_secure=True)}/file"

    @property
    @abstractmethod
    def download_handler_cls(self) -> type[DownloadHandlerProtocol]:
        raise NotImplementedError

    @asynccontextmanager
    async def get_dh(self) -> AsyncGenerator[DownloadHandlerProtocol]:
        settings_dict = self.client_settings
        if settings_dict is None and self.cipher_string is not None:
            settings_dict = {"DOWNLOADER_CLIENT_TLS_CIPHERS": self.cipher_string}
        crawler = get_crawler(DefaultSpider, settings_dict=settings_dict)
        crawler.spider = crawler._create_spider()
        dh = build_from_crawler(self.download_handler_cls, crawler)
        try:
            yield dh
        finally:
            await dh.close()

    @coroutine_test
    async def test_download(self, url: str) -> None:
        request = Request(url)
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.body == b"0123456789"


class TestHttpsWrongHostnameBase(TestSimpleHttpsBase, ABC):
    # above tests use a server certificate for "localhost",
    # client connection to "localhost" too.
    # here we test that even if the server certificate is for another domain,
    # "www.example.com" in this case,
    # the tests still pass
    keyfile = "keys/example-com.key.pem"
    certfile = "keys/example-com.cert.pem"


class TestHttpsInvalidDNSIdBase(TestSimpleHttpsBase, ABC):
    """Connect to HTTPS hosts with IP while certificate uses domain names IDs."""

    host = "127.0.0.1"


class TestHttpsInvalidDNSPatternBase(TestSimpleHttpsBase, ABC):
    """Connect to HTTPS hosts where the certificate are issued to an ip instead of a domain."""

    keyfile = "keys/localhost.ip.key"
    certfile = "keys/localhost.ip.crt"


class TestHttpsCustomCiphersBase(TestSimpleHttpsBase, ABC):
    cipher_string = "CAMELLIA256-SHA"


class TestHttpsDefaultCiphersBase(TestSimpleHttpsBase, ABC):
    """A ``None`` cipher list leaves the TLS library defaults in place."""

    client_settings: dict[str, Any] | None = {"DOWNLOADER_CLIENT_TLS_CIPHERS": None}


class TestHttpsTLSVersionBase(ABC):
    keyfile = "keys/localhost.key"
    certfile = "keys/localhost.crt"

    @property
    @abstractmethod
    def download_handler_cls(self) -> type[DownloadHandlerProtocol]:
        raise NotImplementedError

    @asynccontextmanager
    async def get_dh(
        self, client_tls_min: str | None, client_tls_max: str | None
    ) -> AsyncGenerator[DownloadHandlerProtocol]:
        settings = {}
        if client_tls_min is not None:
            settings["DOWNLOAD_TLS_MIN_VERSION"] = client_tls_min
        if client_tls_max is not None:
            settings["DOWNLOAD_TLS_MAX_VERSION"] = client_tls_max
        crawler = get_crawler(DefaultSpider, settings_dict=settings)
        crawler.spider = crawler._create_spider()
        dh = build_from_crawler(self.download_handler_cls, crawler)
        try:
            yield dh
        finally:
            await dh.close()

    @pytest.mark.parametrize(
        (
            "server_tls_min",
            "server_tls_max",
            "client_tls_min",
            "client_tls_max",
            "expect_success",
        ),
        [
            pytest.param(None, None, None, None, True, id="no-limits"),
            pytest.param(None, None, None, "TLSv1.2", True, id="client-max-tls1.2"),
            pytest.param(None, None, "TLSv1.3", None, True, id="client-min-tls1.3"),
            pytest.param(
                "TLSv1.3",
                None,
                None,
                "TLSv1.2",
                False,
                id="client-max-below-server-min",
            ),
            pytest.param(
                None,
                "TLSv1.2",
                "TLSv1.3",
                None,
                False,
                id="client-min-above-server-max",
            ),
            pytest.param(None, "TLSv1.2", None, "TLSv1.2", True, id="both-tls1.2"),
            pytest.param("TLSv1.3", None, "TLSv1.3", None, True, id="both-tls1.3"),
            pytest.param(
                None,
                None,
                "TLSv1.0",
                None,
                True,
                id="client-min-tls1.0",
                marks=pytest.mark.filterwarnings(
                    r"ignore:ssl\.TLSVersion\.TLSv1 is deprecated:DeprecationWarning"
                ),
            ),
            pytest.param(
                "TLSv1.0",
                None,
                "TLSv1.0",
                None,
                True,
                id="both-min-tls1.0",
                marks=pytest.mark.filterwarnings(
                    r"ignore:ssl\.TLSVersion\.TLSv1 is deprecated:DeprecationWarning"
                ),
            ),
            pytest.param(
                "TLSv1.2",
                "TLSv1.3",
                "TLSv1.2",
                "TLSv1.3",
                True,
                id="both-tls1.2-1.3",
                marks=pytest.mark.xfail(
                    TWISTED_TLS_LIMITS_OFFBY1,
                    reason="Can't set max to 1.3 on this Twisted version",
                    strict=True,
                ),
            ),
        ],
    )
    @coroutine_test
    async def test_download(
        self,
        server_tls_min: str | None,
        server_tls_max: str | None,
        client_tls_min: str | None,
        client_tls_max: str | None,
        expect_success: bool,
    ) -> None:
        with SimpleMockServer(
            self.keyfile,
            self.certfile,
            tls_min_version=server_tls_min,
            tls_max_version=server_tls_max,
        ) as simple_mockserver:
            url = f"https://localhost:{simple_mockserver.port(is_secure=True)}/file"
            request = Request(url)
            async with self.get_dh(client_tls_min, client_tls_max) as dh:
                if expect_success:
                    response = await dh.download_request(request)
                    assert response.body == b"0123456789"
                else:
                    with pytest.raises(
                        (DownloadConnectionRefusedError, DownloadFailedError)
                    ):
                        await dh.download_request(request)

    @coroutine_test
    async def test_invalid_min_version_setting(self) -> None:
        with pytest.raises(
            ValueError, match="Unknown DOWNLOAD_TLS_MIN_VERSION value: invalid"
        ):
            async with self.get_dh(client_tls_min="invalid", client_tls_max=None):
                pass

    @coroutine_test
    async def test_invalid_max_version_setting(self) -> None:
        with pytest.raises(
            ValueError, match="Unknown DOWNLOAD_TLS_MAX_VERSION value: invalid"
        ):
            async with self.get_dh(client_tls_min=None, client_tls_max="invalid"):
                pass


class TestHttpWithCrawlerBase(ABC):
    @property
    @abstractmethod
    def settings_dict(self) -> dict[str, Any] | None:
        raise NotImplementedError

    is_secure = False

    @coroutine_test
    async def test_download_with_content_length(self, mockserver: MockServer) -> None:
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        # http://localhost:8998/partial set Content-Length to 1024, use download_maxsize= 1000 to avoid
        # download it
        await maybe_deferred_to_future(
            crawler.crawl(
                seed=Request(
                    url=mockserver.url("/partial", is_secure=self.is_secure),
                    meta={"download_maxsize": 1000},
                )
            )
        )
        assert crawler.spider
        failure = crawler.spider.meta["failure"]  # type: ignore[attr-defined]
        assert isinstance(failure.value, DownloadCancelledError)

    @coroutine_test
    async def test_download(self, mockserver: MockServer) -> None:
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        await maybe_deferred_to_future(
            crawler.crawl(
                seed=Request(url=mockserver.url("", is_secure=self.is_secure))
            )
        )
        assert crawler.spider
        failure = crawler.spider.meta.get("failure")  # type: ignore[attr-defined]
        assert failure is None
        reason = crawler.spider.meta["close_reason"]  # type: ignore[attr-defined]
        assert reason == "finished"

    @pytest.mark.filterwarnings(
        r"ignore:.*You should use cryptography's X\.509 APIs:DeprecationWarning"
    )
    @coroutine_test
    async def test_response_ssl_certificate(self, mockserver: MockServer) -> None:
        if not self.is_secure:
            pytest.skip("Only applies to HTTPS")
        # copy of TestCrawl.test_response_ssl_certificate()
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        url = mockserver.url("/echo?body=test", is_secure=self.is_secure)
        await crawler.crawl_async(seed=url, mockserver=mockserver)
        assert isinstance(crawler.spider, SingleRequestSpider)
        cert = crawler.spider.meta["responses"][0].certificate
        assert cert is not None
        if isinstance(cert, Certificate):  # Twisted
            assert cert.getSubject().commonName == b"localhost"
            assert cert.getIssuer().commonName == b"localhost"
        elif isinstance(cert, bytes):  # DER bytes
            cert_x509 = load_der_x509_certificate(cert)
            assert cert_x509.subject.rfc4514_string() == "CN=localhost,O=Scrapy,C=IE"
            assert cert_x509.issuer.rfc4514_string() == "CN=localhost,O=Scrapy,C=IE"

    @pytest.mark.filterwarnings(
        r"ignore:.*You should use cryptography's X\.509 APIs:DeprecationWarning"
    )
    @coroutine_test
    async def test_response_ssl_certificate_empty_body(
        self, mockserver: MockServer
    ) -> None:
        if not self.is_secure:
            pytest.skip("Only applies to HTTPS")
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        url = mockserver.url("/status?n=200", is_secure=self.is_secure)
        await crawler.crawl_async(seed=url, mockserver=mockserver)
        assert isinstance(crawler.spider, SingleRequestSpider)
        cert = crawler.spider.meta["responses"][0].certificate
        assert cert is not None
        if isinstance(cert, Certificate):  # Twisted
            assert cert.getSubject().commonName == b"localhost"
        elif isinstance(cert, bytes):  # DER bytes
            cert_x509 = load_der_x509_certificate(cert)
            assert cert_x509.subject.rfc4514_string() == "CN=localhost,O=Scrapy,C=IE"

    @coroutine_test
    async def test_response_ip_address(self, mockserver: MockServer) -> None:
        # copy of TestCrawl.test_response_ip_address()
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        url = mockserver.url("/echo?body=test", is_secure=self.is_secure)
        expected_netloc, _ = urlparse(url).netloc.split(":")
        await crawler.crawl_async(seed=url, mockserver=mockserver)
        assert isinstance(crawler.spider, SingleRequestSpider)
        ip_address = crawler.spider.meta["responses"][0].ip_address
        assert isinstance(ip_address, IPv4Address)
        assert str(ip_address) == socket.gethostbyname(expected_netloc)

    @coroutine_test
    async def test_response_ip_address_empty_body(self, mockserver: MockServer) -> None:
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        url = mockserver.url("/status?n=200", is_secure=self.is_secure)
        expected_netloc, _ = urlparse(url).netloc.split(":")
        await crawler.crawl_async(seed=url, mockserver=mockserver)
        assert isinstance(crawler.spider, SingleRequestSpider)
        ip_address = crawler.spider.meta["responses"][0].ip_address
        assert isinstance(ip_address, IPv4Address)
        assert str(ip_address) == socket.gethostbyname(expected_netloc)

    @coroutine_test
    async def test_bytes_received_stop_download_callback(
        self, mockserver: MockServer
    ) -> None:
        # copy of TestCrawl.test_bytes_received_stop_download_callback()
        crawler = get_crawler(BytesReceivedCallbackSpider, self.settings_dict)
        await crawler.crawl_async(mockserver=mockserver, is_secure=self.is_secure)
        assert isinstance(crawler.spider, BytesReceivedCallbackSpider)
        assert crawler.spider.meta.get("failure") is None
        assert isinstance(crawler.spider.meta["response"], Response)
        assert crawler.spider.meta["response"].body == crawler.spider.meta.get(
            "bytes_received"
        )
        assert (
            len(crawler.spider.meta["response"].body)
            < crawler.spider.full_response_length
        )

    @coroutine_test
    async def test_bytes_received_stop_download_errback(
        self, mockserver: MockServer
    ) -> None:
        # copy of TestCrawl.test_bytes_received_stop_download_errback()
        crawler = get_crawler(BytesReceivedErrbackSpider, self.settings_dict)
        await crawler.crawl_async(mockserver=mockserver, is_secure=self.is_secure)
        assert isinstance(crawler.spider, BytesReceivedErrbackSpider)
        assert crawler.spider.meta.get("response") is None
        assert isinstance(crawler.spider.meta["failure"], Failure)
        assert isinstance(crawler.spider.meta["failure"].value, StopDownload)
        assert isinstance(crawler.spider.meta["failure"].value.response, Response)
        assert crawler.spider.meta[
            "failure"
        ].value.response.body == crawler.spider.meta.get("bytes_received")
        assert (
            len(crawler.spider.meta["failure"].value.response.body)
            < crawler.spider.full_response_length
        )

    @coroutine_test
    async def test_headers_received_stop_download_callback(
        self, mockserver: MockServer
    ) -> None:
        # copy of TestCrawl.test_headers_received_stop_download_callback()
        crawler = get_crawler(HeadersReceivedCallbackSpider, self.settings_dict)
        await crawler.crawl_async(mockserver=mockserver, is_secure=self.is_secure)
        assert isinstance(crawler.spider, HeadersReceivedCallbackSpider)
        assert crawler.spider.meta.get("failure") is None
        assert isinstance(crawler.spider.meta["response"], Response)
        assert crawler.spider.meta["response"].headers == crawler.spider.meta.get(
            "headers_received"
        )

    @coroutine_test
    async def test_headers_received_stop_download_errback(
        self, mockserver: MockServer
    ) -> None:
        # copy of TestCrawl.test_headers_received_stop_download_errback()
        crawler = get_crawler(HeadersReceivedErrbackSpider, self.settings_dict)
        await crawler.crawl_async(mockserver=mockserver, is_secure=self.is_secure)
        assert isinstance(crawler.spider, HeadersReceivedErrbackSpider)
        assert crawler.spider.meta.get("response") is None
        assert isinstance(crawler.spider.meta["failure"], Failure)
        assert isinstance(crawler.spider.meta["failure"].value, StopDownload)
        assert isinstance(crawler.spider.meta["failure"].value.response, Response)
        assert crawler.spider.meta[
            "failure"
        ].value.response.headers == crawler.spider.meta.get("headers_received")


class TestHttpProxyBase(ABC):
    is_secure = False
    # whether the handler supports HTTPS proxies with HTTPS destinations
    handler_supports_tls_in_tls: bool = True

    @property
    @abstractmethod
    def download_handler_cls(self) -> type[DownloadHandlerProtocol]:
        raise NotImplementedError

    @pytest.fixture(scope="session")
    @staticmethod
    def proxy_mockserver() -> Generator[ProxyEchoMockServer]:
        with ProxyEchoMockServer() as proxy:
            yield proxy

    @asynccontextmanager
    async def get_dh(self) -> AsyncGenerator[DownloadHandlerProtocol]:
        crawler = get_crawler(DefaultSpider)
        crawler.spider = crawler._create_spider()
        dh = build_from_crawler(self.download_handler_cls, crawler)
        try:
            yield dh
        finally:
            await dh.close()

    @coroutine_test
    async def test_download_with_proxy(
        self, proxy_mockserver: ProxyEchoMockServer
    ) -> None:
        http_proxy = proxy_mockserver.url("", is_secure=self.is_secure)
        request = Request("http://example.com", meta={"proxy": http_proxy})
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert response.url == request.url
        assert response.body == b"http://example.com/"

    @coroutine_test
    async def test_download_without_proxy(
        self, proxy_mockserver: ProxyEchoMockServer
    ) -> None:
        request = Request(
            proxy_mockserver.url("/path/to/resource", is_secure=self.is_secure)
        )
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert response.url == request.url
        assert response.body == b"/path/to/resource"

    @coroutine_test
    async def test_download_with_proxy_https_timeout(
        self, proxy_mockserver: ProxyEchoMockServer
    ) -> None:
        if NON_EXISTING_RESOLVABLE:
            pytest.skip("Non-existing hosts are resolvable")
        if self.is_secure and not self.handler_supports_tls_in_tls:
            pytest.skip("HTTPS proxies for HTTPS destinations are not supported")
        http_proxy = proxy_mockserver.url("", is_secure=self.is_secure)
        domain = "https://no-such-domain.nosuch"
        request = Request(domain, meta={"proxy": http_proxy, "download_timeout": 0.2})
        async with self.get_dh() as download_handler:
            with pytest.raises(DownloadTimeoutError) as exc_info:
                await download_handler.download_request(request)
        assert domain in str(exc_info.value)

    @coroutine_test
    async def test_download_with_proxy_stalled_connect(self) -> None:
        """A download that times out while the proxy is being asked to open a
        tunnel must not leave the connection to the proxy open."""
        if self.is_secure:
            pytest.skip("The stalling proxy only speaks plain HTTP")
        with StallingProxy() as proxy:
            request = Request(
                "https://example.com",
                meta={"proxy": proxy.url, "download_timeout": 0.2},
            )
            async with self.get_dh() as download_handler:
                with pytest.raises(DownloadTimeoutError):
                    await download_handler.download_request(request)
                connection = await proxy.wait_for_connection()
                assert connection.request.startswith(b"CONNECT example.com:443")
                assert await connection.wait_closed(), (
                    "The connection to the proxy was left open"
                )

    @coroutine_test
    async def test_download_with_proxy_without_http_scheme(
        self, proxy_mockserver: ProxyEchoMockServer
    ) -> None:
        http_proxy = f"{proxy_mockserver.host}:{proxy_mockserver.port()}"
        request = Request("http://example.com", meta={"proxy": http_proxy})
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert response.url == request.url
        assert response.body == b"http://example.com/"


PROXY_KINDS = ["http", "https", "socks5"]


class TestMitmProxyBase(ABC):
    handler_supports_socks: bool = False
    # whether the handler supports proxying to an IPv6 literal destination
    handler_supports_ipv6_destination: bool = True
    # address the proxy listens on, read by the proxy_server fixture
    proxy_host: str = "127.0.0.1"
    # whether the handler supports HTTPS proxies with HTTPS destinations
    handler_supports_tls_in_tls: bool = True

    @property
    @abstractmethod
    def settings_dict(self) -> dict[str, Any] | None:
        raise NotImplementedError

    def _maybe_skip(self, proxy_kind: str, https_dest: bool) -> None:
        if proxy_kind == "socks5" and not self.handler_supports_socks:
            pytest.skip("SOCKS proxies are not supported")
        if (
            proxy_kind == "https"
            and https_dest
            and not self.handler_supports_tls_in_tls
        ):
            pytest.skip("HTTPS proxies for HTTPS destinations are not supported")

    @pytest.mark.parametrize("proxy_server", PROXY_KINDS, indirect=True)
    @pytest.mark.parametrize(
        "https_dest", [False, True], ids=["HTTP dest", "HTTPS dest"]
    )
    @coroutine_test
    async def test_proxy(
        self,
        caplog: pytest.LogCaptureFixture,
        proxy_server: str,
        mockserver: MockServer,
        https_dest: bool,
    ) -> None:
        """HTTP/HTTPS/SOCKS5 proxy, HTTP or HTTPS destination."""
        self._maybe_skip(proxy_server, https_dest)
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        with caplog.at_level(logging.DEBUG):
            await crawler.crawl_async(
                seed=mockserver.url("/status?n=200", is_secure=https_dest)
            )
        assert isinstance(crawler.spider, SingleRequestSpider)
        self._assert_got_response_code(200, caplog.text)
        self._assert_headers(crawler.spider.meta["responses"][0].headers, https_dest)

    @pytest.mark.parametrize("proxy_server", PROXY_KINDS, indirect=True)
    @pytest.mark.parametrize(
        "https_dest", [False, True], ids=["HTTP dest", "HTTPS dest"]
    )
    @coroutine_test
    async def test_proxy_auth_error(
        self,
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
        proxy_server: str,
        mockserver: MockServer,
        https_dest: bool,
    ) -> None:
        """HTTP/HTTPS/SOCKS5 proxy, HTTP or HTTPS destination, wrong proxy creds."""
        self._maybe_skip(proxy_server, https_dest)
        envvar = "https_proxy" if https_dest else "http_proxy"
        monkeypatch.setenv(envvar, wrong_credentials(os.environ[envvar]))
        crawler = get_crawler(SimpleSpider, self.settings_dict)
        with caplog.at_level(logging.DEBUG):
            await crawler.crawl_async(
                mockserver.url("/status?n=200", is_secure=https_dest)
            )
        if proxy_server == "socks5":
            assert "DownloadConnectionRefusedError" in caplog.text
        else:
            # The proxy returns a 407 error code but it does not reach the
            # client; it just sees an exception.
            self._assert_got_auth_exception(caplog.text)

    @pytest.mark.parametrize("proxy_server", PROXY_KINDS, indirect=True)
    @pytest.mark.parametrize(
        "https_dest", [False, True], ids=["HTTP dest", "HTTPS dest"]
    )
    @coroutine_test
    async def test_proxy_dont_leak_auth_header(
        self,
        caplog: pytest.LogCaptureFixture,
        proxy_server: str,
        mockserver: MockServer,
        https_dest: bool,
    ) -> None:
        """HTTP/HTTPS/SOCKS5 proxy, HTTP or HTTPS destination. Check that the
        auth header is not sent to the destination."""
        self._maybe_skip(proxy_server, https_dest)
        request = Request(mockserver.url("/echo", is_secure=https_dest))
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        with caplog.at_level(logging.DEBUG):
            await crawler.crawl_async(seed=request)
        assert isinstance(crawler.spider, SingleRequestSpider)
        self._assert_got_response_code(200, caplog.text)
        self._assert_headers(crawler.spider.meta["responses"][0].headers, https_dest)
        echo = json.loads(crawler.spider.meta["responses"][0].text)
        assert "Proxy-Authorization" not in echo["headers"]

    @pytest.mark.parametrize("proxy_server", PROXY_KINDS, indirect=True)
    @pytest.mark.parametrize(
        "https_dest", [False, True], ids=["HTTP dest", "HTTPS dest"]
    )
    @coroutine_test
    async def test_proxy_redirect(
        self,
        caplog: pytest.LogCaptureFixture,
        proxy_server: str,
        mockserver: MockServer,
        https_dest: bool,
    ) -> None:
        """HTTP/HTTPS/SOCKS5 proxy, HTTP or HTTPS destination, following a
        redirect. Check that the redirected request still goes through the
        proxy and doesn't lose the proxy auth.
        """
        self._maybe_skip(proxy_server, https_dest)
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        with caplog.at_level(logging.DEBUG):
            await crawler.crawl_async(
                seed=mockserver.url("/redirect", is_secure=https_dest)
            )
        assert isinstance(crawler.spider, SingleRequestSpider)
        assert crawler.spider.meta.get("failure") is None
        responses = crawler.spider.meta.get("responses", [])
        assert len(responses) == 1
        assert responses[0].status == 200
        assert responses[0].url == mockserver.url("/redirected", is_secure=https_dest)
        self._assert_got_response_code(200, caplog.text)
        self._assert_headers(responses[0].headers, https_dest)

    @pytest.mark.parametrize("proxy_server", ["http", "https"], indirect=True)
    @pytest.mark.parametrize(
        "https_dest", [False, True], ids=["HTTP dest", "HTTPS dest"]
    )
    @coroutine_test
    async def test_proxy_headers(
        self,
        proxy_server: str,
        mockserver: MockServer,
        https_dest: bool,
    ) -> None:
        """HTTP/HTTPS proxy, HTTP or HTTPS destination, headers for the proxy.

        The proxy echoes the X-Proxy-Echo header that it receives into the
        response, and /echo reports the headers that the target server got.
        """
        self._maybe_skip(proxy_server, https_dest)
        request = Request(
            mockserver.url("/echo", is_secure=https_dest),
            meta={"proxy_headers": {"X-Proxy-Echo": "foo"}},
        )
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        await crawler.crawl_async(seed=request)
        assert isinstance(crawler.spider, SingleRequestSpider)
        response = crawler.spider.meta["responses"][0]
        assert response.headers.get(b"X-Proxy-Echo") == b"foo"
        if https_dest:
            # the tunnel keeps the headers for the proxy away from the target
            # server; without one that is up to the proxy, and mitmproxy, which
            # knows nothing about this header, does pass it on
            assert "X-Proxy-Echo" not in json.loads(response.text)["headers"]

    @pytest.mark.skipif(
        not ipv6_loopback_available(), reason="IPv6 loopback is not available"
    )
    @pytest.mark.parametrize("proxy_server", PROXY_KINDS, indirect=True)
    @pytest.mark.parametrize(
        "https_dest", [False, True], ids=["HTTP dest", "HTTPS dest"]
    )
    @coroutine_test
    async def test_proxy_ipv6_destination(
        self,
        caplog: pytest.LogCaptureFixture,
        proxy_server: str,
        mockserver_ipv6: MockServer,
        https_dest: bool,
    ) -> None:
        """HTTP/HTTPS/SOCKS5 proxy, destination addressed by an IPv6 literal.

        For an HTTPS destination this needs the CONNECT authority to bracket the
        address, otherwise the proxy sees a malformed ``CONNECT ::1:port``.
        """
        if not self.handler_supports_ipv6_destination:
            pytest.skip("IPv6 literal destinations are not supported behind a proxy")
        self._maybe_skip(proxy_server, https_dest)
        crawler = get_crawler(SingleRequestSpider, self.settings_dict)
        with caplog.at_level(logging.DEBUG):
            await crawler.crawl_async(
                seed=mockserver_ipv6.url("/status?n=200", is_secure=https_dest)
            )
        assert isinstance(crawler.spider, SingleRequestSpider)
        self._assert_got_response_code(200, caplog.text)
        self._assert_headers(crawler.spider.meta["responses"][0].headers, https_dest)

    @staticmethod
    def _assert_headers(headers: Headers, https_dest: bool) -> None:
        assert b"X-Via-Mitmproxy" in headers
        if https_dest:
            assert b"X-Via-Mitmproxy-TLS" in headers

    @staticmethod
    def _assert_got_response_code(code: int, log: str) -> None:
        assert str(log).count(f"Crawled ({code})") == 1

    @staticmethod
    def _assert_got_auth_exception(log: str) -> None:
        assert "Proxy Authentication Required" in log or "407" in log


# Tests below are rerun on failure (see pytest_collection_modifyitems() in the
# root conftest.py), so an attempt must give up soon enough for a rerun to be
# cheap.
REAL_WEBSITE_SETTINGS = {"DOWNLOAD_TIMEOUT": 30}


class TestRealWebsiteBase(ABC):
    @property
    @abstractmethod
    def download_handler_cls(self) -> type[DownloadHandlerProtocol]:
        raise NotImplementedError

    @property
    @abstractmethod
    def settings_dict(self) -> dict[str, Any] | None:
        raise NotImplementedError

    @property
    def platform_cert_store_works(self) -> bool:
        """Whether valid certificates can be verified.

        Twisted on Windows cannot do that out of the box, see e.g.
        https://github.com/twisted/twisted/issues/6371.
        """
        return True

    @asynccontextmanager
    async def get_dh(
        self, settings_dict: dict[str, Any] | None = None
    ) -> AsyncGenerator[DownloadHandlerProtocol]:
        crawler = get_crawler(
            DefaultSpider, REAL_WEBSITE_SETTINGS | (settings_dict or {})
        )
        crawler.spider = crawler._create_spider()
        dh = build_from_crawler(self.download_handler_cls, crawler)
        try:
            yield dh
        finally:
            await dh.close()

    @coroutine_test
    async def test_download(self) -> None:
        request = Request("https://books.toscrape.com/")
        async with self.get_dh() as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert "All products | Books to Scrape - Sandbox" in response.text

    @coroutine_test
    async def test_download_with_spider(self) -> None:
        crawler = get_crawler(
            SingleRequestSpider, REAL_WEBSITE_SETTINGS | (self.settings_dict or {})
        )
        await maybe_deferred_to_future(
            crawler.crawl(seed=Request("https://books.toscrape.com/"))
        )
        assert isinstance(crawler.spider, SingleRequestSpider)
        failure = crawler.spider.meta.get("failure")
        assert failure is None
        reason = crawler.spider.meta["close_reason"]
        assert reason == "finished"

    @coroutine_test
    async def test_verify_certs(self) -> None:
        if not self.platform_cert_store_works:
            pytest.skip("Cannot verify certificates")
        request = Request("https://books.toscrape.com/")
        async with self.get_dh(
            {"DOWNLOAD_VERIFY_CERTIFICATES": True}
        ) as download_handler:
            response = await download_handler.download_request(request)
        assert response.status == 200
        assert "All products | Books to Scrape - Sandbox" in response.text

    @pytest.mark.parametrize("verify_certs", [True, False])
    @coroutine_test
    async def test_tls_logging(
        self, caplog: pytest.LogCaptureFixture, verify_certs: bool
    ) -> None:
        if verify_certs and not self.platform_cert_store_works:
            pytest.skip("Cannot verify certificates")
        request = Request("https://books.toscrape.com/")
        async with self.get_dh(
            {
                "DOWNLOADER_CLIENT_TLS_VERBOSE_LOGGING": True,
                "DOWNLOAD_VERIFY_CERTIFICATES": verify_certs,
            }
        ) as download_handler:
            with caplog.at_level("DEBUG"):
                response = await download_handler.download_request(request)
        assert response.status == 200
        assert "SSL connection to books.toscrape.com using protocol" in caplog.text
