from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Generator

    from scrapy.crawler import Crawler


# Crawler whose code is currently executing, if any.
_active_crawler: ContextVar[Crawler | None] = ContextVar(
    "_active_crawler", default=None
)


@contextmanager
def _active_crawler_scope(crawler: Crawler) -> Generator[None, None, None]:
    """Set the active crawler to *crawler* for the duration of the block.

    Restores the previous value with set() instead of reset(), and only where
    the value set here is still in place: the block may be exited from an
    unrelated context, e.g. when an abandoned coroutine is garbage-collected,
    where the token from the original set() is invalid and the current value
    belongs to that context.
    """
    previous = _active_crawler.get()
    _active_crawler.set(crawler)
    try:
        yield
    finally:
        if _active_crawler.get() is crawler:
            _active_crawler.set(previous)
