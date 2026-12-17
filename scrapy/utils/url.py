"""
This module contains general purpose URL functions not found in the standard
library.
"""

from __future__ import annotations

import re
import warnings
from typing import TYPE_CHECKING, TypeAlias
from urllib.parse import ParseResult, urljoin, urlsplit, urlunparse

import w3lib.url
from w3lib.url import any_to_uri, parse_url, safe_url_string

from scrapy.exceptions import ScrapyDeprecationWarning
from scrapy.utils.httpobj import urlparse_cached

if TYPE_CHECKING:
    from collections.abc import Iterable

    from scrapy import Spider
    from scrapy.http import Request, Response

UrlT: TypeAlias = str | bytes | ParseResult


def _is_url(url: str, *, schemes: Iterable[str]) -> bool:
    return urlsplit(url).scheme.lower() in schemes


def _parse_url(url: UrlT | Request | Response) -> ParseResult:
    if isinstance(url, (bytes, ParseResult)):
        return parse_url(url)
    return urlparse_cached(url)


def url_is_from_any_domain(
    url: UrlT | Request | Response, domains: Iterable[str]
) -> bool:
    """Return True if the url belongs to any of the given domains"""
    parsed = _parse_url(url)
    # hostname is lowercased and excludes userinfo, port and IPv6 brackets,
    # unlike netloc. A domain entry may still carry a port (e.g.
    # "example.com:8080") to restrict the match to that port; an entry
    # without a port matches any port.
    host = parsed.hostname
    if not host:
        return False
    try:
        port = parsed.port
    except ValueError:
        port = None
    for domain in domains:
        domain = domain.lower()
        domain_host, sep, domain_port = domain.rpartition(":")
        if sep and domain_port.isdigit() and (":" not in domain_host or domain_host.startswith("[")):
            # "example.com:8080" or "[::1]:8080" style entry. A bare IPv6
            # entry such as "::1" contains further colons and is not a
            # host:port pair.
            if port is None or int(domain_port) != port:
                continue
            domain = domain_host.strip("[]")
        elif domain.startswith("[") and domain.endswith("]"):
            domain = domain[1:-1]
        if host == domain or host.endswith(f".{domain}"):
            return True
    return False


def _spider_domains(spider: type[Spider]) -> Iterable[str]:
    yield spider.name
    allowed_domains = getattr(spider, "allowed_domains", None)
    if isinstance(allowed_domains, property):
        warnings.warn(
            f"{spider.__name__}.allowed_domains is a property. Properties "
            "cannot be evaluated on a spider class, only on a spider "
            "instance, so it will be ignored here. This affects matching "
            "URLs to spiders, e.g. in the shell, fetch and parse commands. "
            "Define allowed_domains as a plain class attribute instead.",
            stacklevel=2,
            category=UserWarning,
        )
        return
    if allowed_domains:
        yield from allowed_domains


def url_is_from_spider(url: UrlT | Request | Response, spider: type[Spider]) -> bool:
    """Return True if the url belongs to the given spider"""
    return url_is_from_any_domain(url, _spider_domains(spider))


def url_has_any_extension(
    url: UrlT | Request | Response, extensions: Iterable[str]
) -> bool:
    """Return True if the url ends with one of the extensions provided"""
    lowercase_path = _parse_url(url).path.lower()
    return any(lowercase_path.endswith(ext) for ext in extensions)


def add_http_if_no_scheme(url: str) -> str:
    """Add http as the default scheme if it is missing from the url."""
    warnings.warn(
        "scrapy.utils.url.add_http_if_no_scheme() is deprecated, use "
        "w3lib.url.add_http_if_no_scheme() instead.",
        ScrapyDeprecationWarning,
        stacklevel=2,
    )
    return w3lib.url.add_http_if_no_scheme(url)


def _is_posix_path(string: str) -> bool:
    return bool(
        re.match(
            r"""
            ^                   # start with...
            (
                \.              # ...a single dot,
                (
                    \. | [^/\.]+  # optionally followed by
                )?                # either a second dot or some characters
                |
                ~   # $HOME
            )?      # optional match of ".", ".." or ".blabla"
            /       # at least one "/" for a file path,
            .       # and something after the "/"
            """,
            string,
            flags=re.VERBOSE,
        )
    )


def _is_windows_path(string: str) -> bool:
    return bool(
        re.match(
            r"""
            ^
            (
                [a-z]:\\
                | \\\\
            )
            """,
            string,
            flags=re.IGNORECASE | re.VERBOSE,
        )
    )


def _is_filesystem_path(string: str) -> bool:
    return _is_posix_path(string) or _is_windows_path(string)


def guess_scheme(url: str) -> str:
    """Add an URL scheme if missing: file:// for filepath-like input or
    http:// otherwise."""
    if _is_filesystem_path(url):
        return any_to_uri(url)
    return w3lib.url.add_http_if_no_scheme(url)


def strip_url(
    url: str,
    strip_credentials: bool = True,
    strip_default_port: bool = True,
    origin_only: bool = False,
    strip_fragment: bool = True,
) -> str:
    """Strip URL string from some of its components:

    - ``strip_credentials`` removes "user:password@"
    - ``strip_default_port`` removes ":80" (resp. ":443", ":21")
      from http:// (resp. https://, ftp://) URLs
    - ``origin_only`` replaces the  path component with "/", also dropping
      the query component; it also strips credentials
    - ``strip_fragment`` drops any #fragment component
    """

    parsed_url = urlparse_cached(url)
    netloc = parsed_url.netloc
    if (strip_credentials or origin_only) and (
        parsed_url.username or parsed_url.password
    ):
        netloc = netloc.split("@")[-1]

    if (
        strip_default_port
        and parsed_url.port
        and (parsed_url.scheme, parsed_url.port)
        in {
            ("http", 80),
            ("https", 443),
            ("ftp", 21),
        }
    ):
        port_suffix = f":{parsed_url.port}"
        netloc = netloc.removesuffix(port_suffix)

    return urlunparse(
        (
            parsed_url.scheme,
            netloc,
            "/" if origin_only else parsed_url.path,
            "" if origin_only else parsed_url.params,
            "" if origin_only else parsed_url.query,
            "" if strip_fragment else parsed_url.fragment,
        )
    )


def _origin(url: str | Request | Response) -> tuple[str, str]:
    """Return the scheme and network location of *url*."""
    parsed_url = urlparse_cached(url)
    return parsed_url.scheme, parsed_url.netloc


def _redirect_url(url: str, location: bytes) -> str:
    """Return the absolute URL that the *location* value of the ``Location``
    header of a response to a request to *url* points to."""
    target = safe_url_string(location)
    parsed_url = urlparse_cached(url)
    if location.startswith(b"//"):
        # safe_url_string() may drop leading slashes of a scheme-relative URL,
        # so build the absolute URL without relying on urljoin().
        target = f"{parsed_url.scheme}://{target.lstrip('/')}"
    redirect_url = urljoin(url, target)
    # A percent-encoded number sign is URI data, not a fragment delimiter.
    if b"#" not in location and parsed_url.fragment:
        redirect_url = urljoin(redirect_url, f"#{parsed_url.fragment}")
    return redirect_url
