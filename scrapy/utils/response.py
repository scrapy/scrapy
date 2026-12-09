"""
This module provides some useful functions for working with
scrapy.http.Response objects
"""

from __future__ import annotations

import mimetypes
import os
import re
import tempfile
import warnings
import webbrowser
from http.client import responses
from io import StringIO
from mimetypes import MimeTypes
from pathlib import Path
from pkgutil import get_data
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import frostwork
from xtractmime import RESOURCE_HEADER_BUFFER_LENGTH as BODY_LIMIT
from xtractmime import extract_mime
from xtractmime.mimegroups import (
    is_html_mime_type,
    is_javascript_mime_type,
    is_json_mime_type,
    is_xml_mime_type,
)

from scrapy.exceptions import ScrapyDeprecationWarning
from scrapy.http import (
    Headers,
    HtmlResponse,
    JsonResponse,
    Response,
    TextResponse,
    XmlResponse,
)
from scrapy.http.response.body_file import BodyFileResponse
from scrapy.http.response.text import MetaRefresh
from scrapy.utils.misc import load_object

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping


_ENCODING_MIME_TYPE_MAP = {
    b"br": b"application/brotli",
    b"compress": b"application/x-compress",
    b"deflate": b"application/zlib",
    b"gzip": b"application/gzip",
    b"zstd": b"application/zstd",
}
_COMPRESSION_ENCODINGS = frozenset(_ENCODING_MIME_TYPE_MAP)
_MIME_TYPES = MimeTypes()
_mime_overrides = get_data("scrapy", "mime.types") or b""
_MIME_TYPES.readfp(StringIO(_mime_overrides.decode()))


def _is_other_text_mime_type(mime_type: bytes) -> bool:
    return (
        mime_type.startswith(b"text/")
        or mime_type == b"application/x-javascript"
        or is_javascript_mime_type(mime_type)
    )


def _get_encoding_or_mime_type_from_headers(
    headers: Headers,
) -> tuple[bytes | None, bytes | None]:
    if b"Content-Encoding" in headers:
        raw_encodings = b",".join(headers.getlist(b"Content-Encoding")).split(b",")
        encodings = [
            encoding
            for encoding in (item.strip().lower() for item in raw_encodings)
            if encoding in _COMPRESSION_ENCODINGS
        ]
        if encodings:
            return encodings[-1], None
    content_type = headers.get(b"Content-Type")
    if content_type and content_type.split(b";")[0].strip().lower() not in (
        b"",
        b"unknown/unknown",
        b"application/unknown",
        b"*/*",
    ):
        return None, content_type
    content_disposition = headers.get(b"Content-Disposition")
    if content_disposition:
        for parameter in content_disposition.split(b";")[1:]:
            name, sep, value = parameter.partition(b"=")
            if not sep or name.strip().lower() != b"filename":
                continue
            path = value.strip().strip(b"\"'").decode("latin-1")
            encoding, mime_type = _get_encoding_or_mime_type_from_path(path)
            if encoding:
                return encoding, None
            return None, mime_type
    return None, None


def _get_encoding_or_mime_type_from_path(
    path: str,
) -> tuple[bytes | None, bytes | None]:
    mime_type, encoding = _MIME_TYPES.guess_type(path, strict=False)
    if encoding:
        return encoding.encode(), None
    if mime_type:
        return None, mime_type.encode()
    return None, None


def _get_response_class_from_mime_type(mime_type: bytes | None) -> type[Response]:
    if not mime_type:
        return Response
    if is_html_mime_type(mime_type):
        return HtmlResponse
    if is_xml_mime_type(mime_type):
        return XmlResponse
    if is_json_mime_type(mime_type) or mime_type in (
        b"application/x-json",
        b"application/json-amazonui-streaming",
    ):
        return JsonResponse
    if _is_other_text_mime_type(mime_type):
        return TextResponse
    return Response


def get_response_class(
    *,
    url: str | None = None,
    body: bytes | None = None,
    declared_mime_type: bytes | None = None,
    http_headers: Headers | Mapping[bytes, bytes] | None = None,
) -> type[Response]:
    """Guess the most appropriate Response class based on the given arguments."""
    mime_type = declared_mime_type
    encoding = None
    if http_headers:
        if not isinstance(http_headers, Headers):
            http_headers = Headers(http_headers)
        encoding, header_mime_type = _get_encoding_or_mime_type_from_headers(
            http_headers
        )
        if encoding is None and mime_type is None:
            mime_type = header_mime_type
    if url is not None:
        url_parts = urlparse(url)
        http_origin = url_parts.scheme in ("http", "https")
        if not http_origin and not encoding:
            encoding, path_mime_type = _get_encoding_or_mime_type_from_path(
                url_parts.path
            )
            if encoding is None and mime_type is None:
                mime_type = path_mime_type
    else:
        http_origin = True
    body = (body or b"")[:BODY_LIMIT]
    if encoding:
        content_types = (
            _ENCODING_MIME_TYPE_MAP.get(encoding) or b"application/" + encoding,
        )
    elif mime_type:
        content_types = (mime_type,)
    else:
        content_types = None
    mime_type = extract_mime(body, content_types=content_types, http_origin=http_origin)
    cls = _get_response_class_from_mime_type(mime_type)
    if cls is not Response or not content_types or encoding or not http_origin:
        return cls
    mime_type = extract_mime(body, http_origin=http_origin)
    return _get_response_class_from_mime_type(mime_type)


def _body_size(response: Response) -> int:
    if isinstance(response, BodyFileResponse):
        return Path(response.body_file).stat().st_size
    return len(response.body)


def get_base_url(response: TextResponse) -> str:
    warnings.warn(
        "scrapy.utils.response.get_base_url() is deprecated, use "
        "TextResponse.base_url instead.",
        ScrapyDeprecationWarning,
        stacklevel=2,
    )
    return response.base_url


_IGNORABLE_TAGS = {"script", "noscript", "template"}


def _get_meta_refresh(response: TextResponse, *, scripting: bool) -> MetaRefresh | None:
    if scripting:
        return response.meta_refresh
    meta_refresh = frostwork.navigation(
        response.body,
        response.url,
        response.encoding,
        base_url=False,
        scripting=False,
    ).meta_refresh
    return None if meta_refresh is None else MetaRefresh(*meta_refresh)


def get_meta_refresh(
    response: TextResponse,
    ignore_tags: Iterable[str] = ("script", "noscript"),
) -> tuple[None, None] | tuple[float, str]:
    warnings.warn(
        "scrapy.utils.response.get_meta_refresh() is deprecated, use "
        "TextResponse.meta_refresh instead.",
        ScrapyDeprecationWarning,
        stacklevel=2,
    )
    ignore_tags = set(ignore_tags)
    if not ignore_tags <= _IGNORABLE_TAGS:
        raise ValueError(
            f"Unsupported ignore_tags: {sorted(ignore_tags - _IGNORABLE_TAGS)}"
        )
    meta_refresh = _get_meta_refresh(response, scripting="noscript" in ignore_tags)
    if meta_refresh is None:
        return None, None
    return meta_refresh.delay, meta_refresh.url


def response_from_dict(d: dict[str, Any]) -> Response:
    """Return a response built from the *d* dict, as returned by
    :meth:`Response.to_dict() <scrapy.http.Response.to_dict>`.

    .. versionadded:: 2.19.0

    If *d* does not indicate a response class, e.g. because it comes from a
    plain :class:`~scrapy.http.Response` object or predates :meth:`~scrapy.http.Response.to_dict`,
    the class is guessed from the response data.
    """
    d = {**d, "headers": Headers(d.get("headers") or {})}
    response_cls: type[Response] = (
        load_object(d["_class"])
        if "_class" in d
        else get_response_class(
            http_headers=d["headers"], url=d["url"], body=d.get("body")
        )
    )
    return response_cls.from_dict(d)


def response_status_message(status: bytes | float | str) -> str:
    """Return status code plus status text descriptive message"""
    status_int = int(status)
    message = responses.get(status_int, "Unknown Status")
    return f"{status_int} {message}"


def _remove_html_comments(body: bytes) -> bytes:
    start = body.find(b"<!--")
    while start != -1:
        end = body.find(b"-->", start + 1)
        if end == -1:
            return body[:start]
        body = body[:start] + body[end + 3 :]
        start = body.find(b"<!--")
    return body


_DOCTYPE_RE = re.compile(rb"\s*<!doctype[^<>]*>", re.IGNORECASE)


def open_in_browser(
    response: Response,
    _openfunc: Callable[[str], Any] = webbrowser.open,
) -> Any:
    """Open *response* in a local web browser, adjusting the `base tag`_ for
    external links to work, e.g. so that images and styles are displayed.

    .. _base tag: https://www.w3schools.com/tags/tag_base.asp

    For example:

    .. code-block:: python

        from scrapy.utils.response import open_in_browser


        def parse_details(self, response):
            if "item name" not in response.text:
                open_in_browser(response)

    On the Windows Subsystem for Linux, set the ``BROWSER`` environment
    variable to `wslview <https://github.com/wslutilities/wslu>`_ to open the
    response in a Windows browser, which cannot read Linux paths otherwise.
    """
    body = response.body
    if isinstance(response, HtmlResponse):
        # Web browsers move a base tag that precedes the head element into it,
        # so the head element does not need to be found, which is not always
        # possible. The base tag must come after the doctype declaration, if
        # any, to keep the browser out of quirks mode. It takes precedence over
        # any base tag of the response, and matches it when there is one.
        doctype = _DOCTYPE_RE.match(body)
        index = doctype.end() if doctype else 0
        base_tag = f'<base href="{response.base_url}">'.encode()
        body = body[:index] + base_tag + body[index:]
        ext = ".html"
    elif isinstance(response, TextResponse):
        ext = ".txt"
    else:
        content_type = (response.headers.get(b"Content-Type") or b"").decode("latin-1")
        mimetype = content_type.split(";")[0].strip().lower()
        ext = mimetypes.guess_extension(mimetype) or ""
        if not ext:
            raise TypeError(f"Unsupported response type: {response.__class__.__name__}")
    fd, fname = tempfile.mkstemp(ext)
    os.write(fd, body)
    os.close(fd)
    return _openfunc(f"file://{fname}")
