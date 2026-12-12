"""Utils for built-in HTTP download handlers."""

from __future__ import annotations

from contextlib import contextmanager
from http.cookiejar import CookieJar
from typing import TYPE_CHECKING, Any, TypeVar

from twisted.internet.defer import CancelledError
from twisted.internet.error import ConnectionRefusedError as TxConnectionRefusedError
from twisted.internet.error import DNSLookupError
from twisted.internet.error import TimeoutError as TxTimeoutError
from twisted.python.failure import Failure
from twisted.web.client import ResponseFailed
from twisted.web.error import SchemeNotSupported

from scrapy import responsetypes
from scrapy.exceptions import (
    CannotResolveHostError,
    DownloadCancelledError,
    DownloadConnectionRefusedError,
    DownloadFailedError,
    DownloadTimeoutError,
    ResponseHeadersTooLargeError,
    StopDownload,
    UnsupportedURLSchemeError,
)
from scrapy.http import BodyFileResponse, Headers
from scrapy.utils.log import logger
from scrapy.utils.python import to_bytes

if TYPE_CHECKING:
    import os
    from collections.abc import Iterable, Iterator, Sequence
    from http.client import HTTPResponse
    from http.cookiejar import Cookie
    from ipaddress import IPv4Address, IPv6Address
    from urllib.request import Request as ULRequest

    from scrapy import Request
    from scrapy.crawler import Crawler
    from scrapy.http import Response


class NullCookieJar(CookieJar):  # pragma: no cover
    """A CookieJar that rejects all cookies."""

    def extract_cookies(self, response: HTTPResponse, request: ULRequest) -> None:
        pass

    def set_cookie(self, cookie: Cookie) -> None:
        pass


@contextmanager
def wrap_twisted_exceptions() -> Iterator[None]:
    """Context manager that wraps Twisted exceptions into Scrapy exceptions."""
    try:
        yield
    except SchemeNotSupported as e:
        raise UnsupportedURLSchemeError(str(e)) from e
    except CancelledError as e:
        raise DownloadCancelledError(str(e)) from e
    except TxConnectionRefusedError as e:
        raise DownloadConnectionRefusedError(str(e)) from e
    except DNSLookupError as e:
        raise CannotResolveHostError(str(e)) from e
    except ResponseFailed as e:
        # Twisted reports parsing errors as the underlying reason of a generic
        # failure; report the ones we raise ourselves as themselves. Reasons may
        # be either Failure objects or plain exceptions.
        for reason in e.reasons:
            value = reason.value if isinstance(reason, Failure) else reason
            if isinstance(value, ResponseHeadersTooLargeError):
                raise value from e
        raise DownloadFailedError(str(e)) from e
    except TxTimeoutError as e:
        raise DownloadTimeoutError(str(e)) from e


def check_stop_download(
    signal: object, crawler: Crawler, request: Request, **kwargs: Any
) -> StopDownload | None:
    """Send the given signal and check if any of its handlers raised
    :exc:`~scrapy.exceptions.StopDownload`.

    Return the raised exception or ``None``.
    """
    signal_result = crawler.signals.send_catch_log(
        signal=signal,
        request=request,
        spider=crawler.spider,
        **kwargs,
    )
    for handler, result in signal_result:
        if isinstance(result, StopDownload):
            logger.debug(
                f"Download stopped for {request} from signal handler {handler.__qualname__}"
            )
            return result

    return None


def make_response(
    url: str,
    status: int,
    headers: Headers,
    body: bytes = b"",
    flags: list[str] | None = None,
    certificate: Any = None,
    ip_address: IPv4Address | IPv6Address | None = None,
    protocol: str | None = None,
    stop_download: StopDownload | None = None,
    body_file: str | os.PathLike[str] | None = None,
) -> Response:
    kwargs: dict[str, Any] = {
        "url": url,
        "status": status,
        "headers": headers,
        "flags": flags,
        "certificate": certificate,
        "ip_address": ip_address,
        "protocol": protocol,
    }
    response: Response
    if body_file is not None:
        assert not body
        response = BodyFileResponse(**kwargs, body_file=body_file)
    else:
        respcls = responsetypes.responsetypes.from_args(
            headers=headers, url=url, body=body
        )
        response = respcls(**kwargs, body=body)
    if stop_download:
        response.flags.append("download_stopped")
        if stop_download.fail:
            stop_download.response = response
            raise stop_download
    return response


def get_maxsize_msg(size: int, limit: int, request: Request, *, expected: bool) -> str:
    prefix = "Expected to receive" if expected else "Received"
    return (
        f"{prefix} {size} bytes which is larger than download "
        f"max size ({limit}) in request {request}."
    )


def get_warnsize(meta: dict[str, Any], default: int) -> int:
    """Return the download warn size for a request with the given *meta*.

    A request-specific ``download_maxsize`` disables the *default* warn size,
    since a user who sets a request-specific size limit expects that size.
    """
    if "download_warnsize" in meta:
        warnsize: int = meta["download_warnsize"]
        return warnsize
    if "download_maxsize" in meta:
        return 0
    return default


def get_warnsize_msg(size: int, limit: int, request: Request, *, expected: bool) -> str:
    prefix = "Expected to receive" if expected else "Received"
    return (
        f"{prefix} {size} bytes which is larger than download "
        f"warn size ({limit}) in request {request}."
    )


def get_headers_maxsize_msg(size: int | None, limit: int, url: str) -> str:
    # size is None when the underlying HTTP client only reports that the limit
    # was exceeded, and not by how much.
    prefix = (
        "Received response headers"
        if size is None
        else f"Received {size} bytes of response headers"
    )
    return (
        f"{prefix}, which is larger than the download headers max size "
        f"({limit}), while requesting {url}."
    )


def get_headers_warnsize_msg(size: int, limit: int, url: str) -> str:
    return (
        f"Received {size} bytes of response headers, which is larger than the "
        f"download headers warn size ({limit}), while requesting {url}."
    )


def get_dataloss_msg(url: str) -> str:
    return (
        f"Got data loss in {url}. If you want to process broken "
        f"responses set the setting DOWNLOAD_FAIL_ON_DATALOSS = False"
        f" -- This message won't be shown in further requests"
    )


def normalize_bind_address(
    value: str | tuple[str, int] | None,
) -> tuple[str, int] | None:
    if isinstance(value, str):
        return (value, 0)
    return value


def get_proxy_headers(request: Request) -> tuple[tuple[str, str], ...]:
    """Return the headers to send to the proxy, from the ``proxy_headers``
    request metadata key, as name-value pairs.

    Pairs are sorted so that handlers that key their connections on them treat
    header sets that only differ in order as the same set.
    """
    proxy_headers = request.meta.get("proxy_headers")
    if not proxy_headers:
        return ()
    return tuple(
        sorted(
            (name.decode(errors="replace"), value.decode(errors="replace"))
            for name, value in Headers(proxy_headers).raw
        )
    )


def normalize_header_order(names: Iterable[str | bytes]) -> tuple[bytes, ...]:
    return tuple(to_bytes(name).lower() for name in names)


def get_header_order(request: Request, default: tuple[bytes, ...]) -> tuple[bytes, ...]:
    """Return the lowercase header order for *request*: its
    :reqmeta:`request_header_order` if set, else *default*."""
    order = request.meta.get("request_header_order")
    if order is None:
        return default
    return normalize_header_order(order)


_T = TypeVar("_T")


def sort_header_items(
    items: Iterable[tuple[bytes, _T]], order: Sequence[bytes]
) -> list[tuple[bytes, _T]]:
    """Sort ``(name, value)`` pairs so that names in *order* come first, in
    that order, and other names follow in their original order.

    Names are matched case-insensitively. *order* must be lowercase.
    """
    if not order:
        return list(items)
    rank: dict[bytes, int] = {}
    for i, name in enumerate(order):
        rank.setdefault(name, i)
    unlisted = len(rank)
    return sorted(items, key=lambda item: rank.get(item[0].lower(), unlisted))
