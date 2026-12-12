"""
This is the Scrapy engine which controls the Scheduler, Downloader and Spider.

For more information see docs/topics/architecture.rst

"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import warnings
from contextvars import ContextVar
from enum import Enum
from functools import partial
from time import time
from typing import TYPE_CHECKING, Any

from twisted.internet.defer import CancelledError, Deferred, inlineCallbacks
from twisted.python.failure import Failure

from scrapy import signals
from scrapy.core._scraper import Scraper
from scrapy.core.downloader import _start_delay_countdown
from scrapy.core.scheduler import BaseScheduler
from scrapy.exceptions import (
    CloseSpider,
    DontCloseSpider,
    DownloadCancelledError,
    IgnoreRequest,
    ScrapyDeprecationWarning,
)
from scrapy.http import Request, Response
from scrapy.http.request import _active_crawler_scope
from scrapy.utils._stopmode import _max_stop_mode, _normalize_stop_mode, _StopMode
from scrapy.utils.asyncio import (
    AsyncioLoopingCall,
    call_later,
    create_looping_call,
    is_asyncio_available,
    sleep,
)
from scrapy.utils.defer import (
    _schedule_coro,
    deferred_from_coro,
    ensure_awaitable,
    maybe_deferred_to_future,
)
from scrapy.utils.deprecate import argument_is_required
from scrapy.utils.log import failure_to_exc_info, logformatter_adapter
from scrapy.utils.misc import build_from_crawler, load_object
from scrapy.utils.python import global_object_name
from scrapy.utils.reactor import CallLaterOnce

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine, Generator

    from twisted.internet.task import LoopingCall

    from scrapy.core.downloader import Downloader
    from scrapy.crawler import Crawler
    from scrapy.logformatter import LogFormatter
    from scrapy.settings import BaseSettings, Settings
    from scrapy.signalmanager import SignalManager
    from scrapy.spiders import Spider


logger = logging.getLogger(__name__)
_idle_signal_context: ContextVar[object | None] = ContextVar(
    "_idle_signal_context", default=None
)


def _supports_skip_dupefilter_once(scheduler: BaseScheduler) -> bool:
    # A subclass that overrides enqueue_request() does not inherit support.
    cls = type(scheduler)
    owner = next(
        (
            c
            for c in cls.__mro__
            if "enqueue_request" in vars(c)
            or "supports_skip_dupefilter_once" in vars(c)
        ),
        cls,
    )
    return bool(vars(owner).get("supports_skip_dupefilter_once", False))


class EngineState(Enum):
    """The lifecycle state of :class:`ExecutionEngine`.

    .. versionadded:: 2.20.0

    The engine goes through these states in order, possibly skipping some.
    """

    CREATED = "created"
    """The engine has been created but no spider has been opened yet."""

    SPIDER_OPENING = "spider_opening"
    """The spider is being opened. The :signal:`spider_opened` signal may be in
    flight."""

    SPIDER_OPEN = "spider_open"
    """The spider is open but the engine has not been started yet. Requests can
    be made via :meth:`~scrapy.core.engine.ExecutionEngine.download_async`."""

    STARTING = "starting"
    """The engine is being started. The :signal:`engine_started` signal may be
    in flight."""

    RUNNING = "running"
    """The engine is running. Start requests and requests from callbacks are
    processed."""

    SPIDER_CLOSING = "spider_closing"
    """The spider is being closed. The :signal:`spider_closed` signal may be in
    flight. The engine is no longer considered running. Scheduled requests are
    no longer sent."""

    STOPPING = "stopping"
    """The spider has been closed. The :signal:`engine_started` or
    :signal:`engine_stopped` signal may be in flight."""

    STOPPED = "stopped"
    """The engine has been stopped and cannot be reused."""


_STATE_TRANSITIONS: dict[EngineState, frozenset[EngineState]] = {
    # Shortcut to STOPPED: stopping without a spider
    EngineState.CREATED: frozenset({EngineState.SPIDER_OPENING, EngineState.STOPPED}),
    EngineState.SPIDER_OPENING: frozenset({EngineState.SPIDER_OPEN}),
    # Shortcut to SPIDER_CLOSING: stopping without starting
    EngineState.SPIDER_OPEN: frozenset(
        {EngineState.STARTING, EngineState.SPIDER_CLOSING}
    ),
    # Shortcut to SPIDER_CLOSING: stopping from an engine_started handler
    EngineState.STARTING: frozenset({EngineState.RUNNING, EngineState.SPIDER_CLOSING}),
    EngineState.RUNNING: frozenset({EngineState.SPIDER_CLOSING}),
    # Shortcut to STOPPED: stopping without starting
    EngineState.SPIDER_CLOSING: frozenset({EngineState.STOPPING, EngineState.STOPPED}),
    EngineState.STOPPING: frozenset({EngineState.STOPPED}),
    EngineState.STOPPED: frozenset(),
}


class _Slot:
    def __init__(
        self,
        close_if_idle: bool,
        nextcall: CallLaterOnce[[], None],
        scheduler: BaseScheduler,
    ) -> None:
        self.closing: Deferred[None] | None = None
        self.inprogress: set[Request] = set()
        self.close_if_idle: bool = close_if_idle
        self.nextcall: CallLaterOnce[[], None] = nextcall
        self.scheduler: BaseScheduler = scheduler
        self.heartbeat: AsyncioLoopingCall[[], None] | LoopingCall = (
            create_looping_call(nextcall.schedule)
        )

    def add_request(self, request: Request) -> None:
        self.inprogress.add(request)

    def remove_request(self, request: Request) -> None:
        self.inprogress.remove(request)
        self._maybe_fire_closing()

    async def close(self) -> None:
        self.closing = Deferred()
        self._maybe_fire_closing()
        await maybe_deferred_to_future(self.closing)

    def _maybe_fire_closing(self) -> None:
        if self.closing is not None and not self.inprogress:
            assert not self.closing.called
            self.nextcall.cancel()
            if self.heartbeat.running:
                self.heartbeat.stop()
            self.closing.callback(None)


class ExecutionEngine:
    """The execution engine manages all the core :ref:`components
    <topics-components>`, such as the :ref:`scheduler <topics-scheduler>`, the
    downloader, or the :ref:`spider <topics-spiders>`, at run time.

    Some components access the engine through :attr:`Crawler.engine
    <scrapy.crawler.Crawler.engine>` to access or modify other components, or
    use core functionality such as closing the running spider.
    """

    _SLOT_HEARTBEAT_INTERVAL: float = 5.0

    def __init__(
        self,
        crawler: Crawler,
        spider_closed_callback: (
            Callable[[Spider], Coroutine[Any, Any, None] | Deferred[None] | None] | None
        ) = None,
    ) -> None:
        self.crawler: Crawler = crawler
        self.settings: Settings = crawler.settings
        self.signals: SignalManager = crawler.signals
        self.logformatter: LogFormatter = crawler.logformatter
        self._slot: _Slot | None = None
        self._warned_skip_dupefilter_once: bool = False
        self.spider: Spider | None = None
        self._state: EngineState = EngineState.CREATED
        # The reason and error flag of a close requested while the spider is
        # opening.
        self._pending_close: tuple[str, bool] | None = None
        self._stop_mode: _StopMode = "graceful"
        self._downloader_fast_stopped: bool = False
        self.paused: bool = False
        if spider_closed_callback is not None:
            warnings.warn(
                "The spider_closed_callback argument of ExecutionEngine is"
                " deprecated: closing the spider now stops the engine, and"
                " Crawler.crawl_async() completes when that happens.",
                ScrapyDeprecationWarning,
                stacklevel=2,
            )
        self._spider_closed_callback: (
            Callable[[Spider], Coroutine[Any, Any, None] | Deferred[None] | None] | None
        ) = spider_closed_callback
        self.start_time: float | None = None
        self._start: AsyncIterator[Any] | None = None
        # Whether Spider.start() raised, i.e. some start items or requests may
        # never have reached the engine.
        self._start_error: bool = False
        self._closewait: Deferred[None] | None = None
        self._sending_engine_started: bool = False
        self._idle_signal_marker: object | None = None
        self._idle_signal_task: Deferred[None] | None = None
        self._start_request_processing_awaitable: (
            asyncio.Future[None] | Deferred[None] | None
        ) = None
        downloader_cls: type[Downloader] = load_object(self.settings["DOWNLOADER"])
        try:
            self.scheduler_cls: type[BaseScheduler] = self._get_scheduler_class(
                crawler.settings
            )
            self.downloader: Downloader = downloader_cls(crawler)
            self._downloader_fetch_needs_spider: bool = argument_is_required(
                self.downloader.fetch, "spider"
            )
            if self._downloader_fetch_needs_spider:
                warnings.warn(
                    f"The fetch() method of {global_object_name(downloader_cls)} requires a spider argument,"
                    f" this is deprecated and the argument will not be passed in future Scrapy versions.",
                    ScrapyDeprecationWarning,
                    stacklevel=2,
                )

            self._scraper: Scraper = Scraper(crawler)
        except Exception:
            if hasattr(self, "downloader"):
                self.downloader.close()
            raise

    def _get_scheduler_class(self, settings: BaseSettings) -> type[BaseScheduler]:
        scheduler_cls: type[BaseScheduler] = load_object(settings["SCHEDULER"])
        if not issubclass(scheduler_cls, BaseScheduler):
            raise TypeError(
                f"The provided scheduler class ({settings['SCHEDULER']})"
                " does not fully implement the scheduler interface"
            )
        return scheduler_cls

    @property
    def scheduler(self) -> BaseScheduler | None:
        """The scheduler in use, or ``None`` before the spider has started.

        .. versionadded:: 2.19.0
        """
        return self._slot.scheduler if self._slot is not None else None

    @property
    def state(self) -> EngineState:
        """The current lifecycle state of the engine.

        .. versionadded:: 2.20.0
        """
        return self._state

    @property
    def response_active_size(self) -> int:
        """Size, in bytes, that counts toward :setting:`RESPONSE_MAX_ACTIVE_SIZE`.

        .. versionadded:: 2.20.0
        """
        return self.downloader.middleware._total_active_size

    @property
    def scraper(self) -> Scraper:
        warnings.warn(
            "ExecutionEngine.scraper is deprecated. To get a spider middleware"
            " or item pipeline instance, use Crawler.get_spider_middleware() or"
            " Crawler.get_item_pipeline(). To get internal counters (e.g. itemproc_size)"
            " use appropriate engine properties (e.g. ExecutionEngine.items_in_progress).",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )
        return self._scraper

    @property
    def requests_in_progress(self) -> frozenset[Request]:
        """A snapshot of the requests that the engine has taken and not
        finished with yet.

        .. versionadded:: VERSION

        A request from the scheduler is in progress until its callback or
        errback, and the :ref:`item pipelines <topics-item-pipeline>` that
        process its items, are done. A request passed to :meth:`download_async`
        is in progress until it is downloaded.
        """
        if self._slot is None:
            return frozenset()
        return frozenset(self._slot.inprogress)

    @property
    def items_in_progress(self) -> int:
        """Number of items that the :ref:`item pipelines
        <topics-item-pipeline>` are processing.

        .. versionadded:: VERSION
        """
        if self._scraper.slot is None:
            return 0
        return self._scraper.slot.itemproc_size

    @property
    def running(self) -> bool:
        """Whether the engine is in the :attr:`EngineState.RUNNING` state.

        .. versionchanged:: 2.20.0
            Became a read-only property.
        """
        return self._state is EngineState.RUNNING

    @running.setter
    def running(self, value: bool) -> None:
        warnings.warn(
            "Setting ExecutionEngine.running is deprecated and has no effect.",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )

    def _transition_to(self, state: EngineState) -> None:
        """Set the state, validating the transition.

        If the transition is invalid, a warning is logged and the transition
        still happens.
        """
        if state not in _STATE_TRANSITIONS[self._state]:
            logger.warning(
                f"Invalid engine state transition: {self._state.name} → {state.name}",
                stack_info=True,
            )
        self._state = state

    def start(
        self, _start_request_processing: bool = True
    ) -> Deferred[None]:  # pragma: no cover
        warnings.warn(
            "ExecutionEngine.start() is deprecated, use start_async() instead",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )
        return deferred_from_coro(self.start_async())

    async def start_async(self) -> None:
        """Start the execution engine.

        .. versionadded:: 2.14

        .. versionchanged:: 2.20.0
            In earlier versions, if the spider was not open, it sent the
            :signal:`engine_started` signal instead of raising
            :exc:`RuntimeError`.

        Completes when the engine is stopped.

        Raises :exc:`RuntimeError` if the spider is not open, or if the engine
        has already been started or stopped.
        """
        if self._state is not EngineState.SPIDER_OPEN:
            raise RuntimeError(
                f"Cannot start the engine in the {self._state.name} state"
            )
        self.start_time = time()
        self._transition_to(EngineState.STARTING)
        # Fired by _finish_stop() once the engine is stopped.
        self._closewait = Deferred()
        self._sending_engine_started = True
        await self.signals.send_catch_log_async(signal=signals.engine_started)
        self._sending_engine_started = False
        # Make sure that the engine_started handler didn't initiate stopping.
        if self.state is EngineState.STARTING:
            self._transition_to(EngineState.RUNNING)
            coro = self._start_request_processing()
            if is_asyncio_available():
                # not wrapping in a Deferred here to avoid https://github.com/twisted/twisted/issues/12470
                # (can happen when this is cancelled, e.g. in test_close_during_start_iteration())
                self._start_request_processing_awaitable = asyncio.create_task(coro)
            else:
                self._start_request_processing_awaitable = Deferred.fromCoroutine(coro)
        elif self.state is EngineState.STOPPING:
            # The spider was closed while engine_started handlers were
            # running, and close_spider_async() left the rest to this method.
            await self._finish_stop()
        with contextlib.suppress(asyncio.exceptions.CancelledError):
            await maybe_deferred_to_future(self._closewait)

    def stop(
        self, *, mode: _StopMode = "graceful"
    ) -> Deferred[None]:  # pragma: no cover
        warnings.warn(
            "ExecutionEngine.stop() is deprecated, use stop_async() instead",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )
        return deferred_from_coro(self.stop_async(mode=mode))

    async def stop_async(self, *, mode: _StopMode = "graceful") -> None:
        """Stop the execution engine by closing the spider with the
        ``shutdown`` reason.

        .. versionadded:: 2.14

        .. versionchanged:: 2.20.0
            This is now a shortcut for :meth:`close_spider_async`, see its docs
            for the behavior in different engine states, including when it
            completes.
        """
        mode = _normalize_stop_mode(mode, allow_force=False)
        await self.close_spider_async(reason="shutdown", mode=mode)

    def close(self) -> Deferred[None]:  # pragma: no cover
        warnings.warn(
            "ExecutionEngine.close() is deprecated, use close_async() instead",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )
        return deferred_from_coro(self.close_async())

    async def close_async(
        self, *, reason: str = "shutdown", error: bool = False
    ) -> None:
        """Stop the execution engine.

        This is safe to call in any engine state. If a spider has been opened,
        this is an alias for :meth:`close_spider_async`.
        """
        if self._state is EngineState.CREATED:
            # Only the downloader needs closing.
            await self._close_downloader()
            self._transition_to(EngineState.STOPPED)
            return
        await self.close_spider_async(reason=reason, error=error)

    def pause(self) -> None:
        self.paused = True

    def unpause(self) -> None:
        self.paused = False

    async def _process_start_next(self) -> None:
        """Processes the next item or request from Spider.start().

        If a request, it is scheduled. If an item, it is sent to item
        pipelines.
        """
        assert self._start is not None
        # Lets Request.__await__() find this crawler while Spider.start() runs.
        with _active_crawler_scope(self.crawler):
            try:
                item_or_request = await anext(self._start)
            except StopAsyncIteration:
                self._start = None
            except CloseSpider as exception:
                self._start = None
                _schedule_coro(
                    self.close_spider_async(
                        reason=exception.reason or "cancelled", error=exception.error
                    )
                )
            except Exception as exception:
                self._start = None
                self._start_error = True
                logger.exception("Error while reading start items and requests")
                self.signals.send_catch_log(
                    signal=signals.spider_error,
                    failure=Failure(),
                    response=None,
                    spider=self.spider,
                )
                self.crawler.stats.inc_value("spider_exceptions/count")
                self.crawler.stats.inc_value(
                    f"spider_exceptions/{type(exception).__name__}"
                )
            else:
                if not self.spider:
                    return  # spider already closed
                if isinstance(item_or_request, Request):
                    self.crawl(item_or_request)
                else:
                    assert self._slot is not None
                    self._scraper._start_itemproc_nowait(item_or_request)
                    self._slot.nextcall.schedule()

    async def _start_request_processing(self) -> None:
        """Starts consuming Spider.start() output and sending scheduled
        requests."""
        # Starts the processing of scheduled requests, as well as a periodic
        # call to that processing method for scenarios where the scheduler
        # reports having pending requests but returns none.
        try:
            assert self._slot is not None  # typing
            self._slot.nextcall.schedule()
            self._slot.heartbeat.start(self._SLOT_HEARTBEAT_INTERVAL)

            while self._start and self.spider and self.running:
                await self._process_start_next()
                if not self.needs_backout():
                    # Give room for the outcome of self._process_start_next() to be
                    # processed before continuing with the next iteration.
                    self._slot.nextcall.schedule()
                    await self._slot.nextcall.wait()
        except (asyncio.exceptions.CancelledError, CancelledError):
            # self.stop_async() has cancelled us, nothing to do
            return
        except Exception:
            # an error happened, log it and stop the engine
            self._start_request_processing_awaitable = None
            logger.exception(
                "Error while processing requests from start()",
                extra={"spider": self.spider},
            )
            await self.stop_async()

    def _start_scheduled_requests(self) -> None:
        if self._state is not EngineState.RUNNING or self.paused:
            return
        assert self._slot is not None

        while not self.needs_backout():
            if not self._start_scheduled_request():
                break

        if (
            self._idle_signal_marker is None
            and self._slot.close_if_idle
            and self.spider_is_idle()
        ):
            marker = object()
            self._idle_signal_marker = marker
            task = deferred_from_coro(self._spider_idle(marker))
            self._idle_signal_task = task
            task.addBoth(self._finish_idle_signal)

    def needs_backout(self) -> bool:
        """Returns ``True`` if no more requests can be sent at the moment, or
        ``False`` otherwise.

        See :ref:`start-requests-lazy` for an example.
        """
        return (
            not self.running
            or not self._slot
            or bool(self._slot.closing)
            or self.downloader.needs_backout()
        )

    def _remove_request(self, _: Any, request: Request) -> None:
        assert self._slot
        self._slot.remove_request(request)

    def _start_scheduled_request(self) -> bool:
        assert self._slot is not None  # typing
        assert self.spider is not None  # typing

        request = self._slot.scheduler.next_request()
        if request is None:
            self.signals.send_catch_log(signals.scheduler_empty)
            return False

        self._slot.add_request(request)
        d: Deferred[Response | Request] = self._download(request)
        d.addBoth(self._handle_downloader_output, request)
        d.addErrback(
            lambda f: logger.info(
                "Error while handling downloader output",
                exc_info=failure_to_exc_info(f),
                extra={"spider": self.spider},
            )
        )

        d2: Deferred[None] = d.addBoth(partial(self._remove_request, request=request))
        d2.addErrback(
            lambda f: logger.info(
                "Error while removing request from slot",
                exc_info=failure_to_exc_info(f),
                extra={"spider": self.spider},
            )
        )
        slot = self._slot
        d2.addBoth(lambda _: slot.nextcall.schedule())
        d2.addErrback(
            lambda f: logger.info(
                "Error while scheduling new request",
                exc_info=failure_to_exc_info(f),
                extra={"spider": self.spider},
            )
        )
        return True

    @inlineCallbacks
    def _handle_downloader_output(
        self, result: Request | Response | Failure, request: Request
    ) -> Generator[Deferred[Any], Any, None]:
        if (
            isinstance(result, Failure)
            and self._stop_mode == "fast"
            and result.check(
                DownloadCancelledError,
                CancelledError,
                asyncio.exceptions.CancelledError,
            )
        ):
            return

        # downloader middleware can return requests (for example, redirects)
        if isinstance(result, Request):
            self.crawl(result)
            return

        try:
            yield self._scraper.enqueue_scrape(result, request)
        except Exception:
            assert self.spider is not None
            logger.exception(
                "Error while enqueuing scrape", extra={"spider": self.spider}
            )

    def spider_is_idle(self) -> bool:
        if self._slot is None:
            raise RuntimeError("Engine slot not assigned")
        if not self._scraper.slot.is_idle():  # type: ignore[union-attr]
            return False
        if self._slot.inprogress:  # the downloader may not have these requests yet
            return False
        if self.downloader.active:  # downloader has pending requests
            return False
        if self._start is not None:  # not all start requests are handled
            return False
        return not self._slot.scheduler.has_pending_requests()

    def _drained(self) -> bool:
        """Return whether the spider close has stopped waiting for the
        requests in progress.

        The close then closes the downloader and the scheduler, so new
        requests can be neither downloaded nor scheduled.
        """
        return self._slot is None or (
            self._slot.closing is not None and self._slot.closing.called
        )

    def crawl(self, request: Request) -> None:
        """Inject the request into the spider <-> downloader pipeline"""
        if self.spider is None:
            raise RuntimeError(f"No open spider to crawl: {request}")
        if self._drained():
            raise RuntimeError(f"Cannot crawl {request}: the spider is closing")
        self._schedule_request(request)
        self._slot.nextcall.schedule()  # type: ignore[union-attr]

    def _schedule_request(self, request: Request) -> None:
        _start_delay_countdown(request)
        request_scheduled_result = self.signals.send_catch_log(
            signals.request_scheduled,
            request=request,
            spider=self.spider,
            dont_log=IgnoreRequest,
        )
        for _, result in request_scheduled_result:
            if isinstance(result, IgnoreRequest):
                return
        assert self._slot is not None
        if request.meta.get(
            "skip_dupefilter_once"
        ) and not _supports_skip_dupefilter_once(self._slot.scheduler):
            del request.meta["skip_dupefilter_once"]
            request.dont_filter = True
            if not self._warned_skip_dupefilter_once:
                self._warned_skip_dupefilter_once = True
                warnings.warn(
                    f"{global_object_name(type(self._slot.scheduler))} does "
                    f"not set supports_skip_dupefilter_once to True, so "
                    f"requests with the skip_dupefilter_once meta key get "
                    f"dont_filter=True instead, which requests derived from "
                    f"them inherit. Support for such schedulers is deprecated.",
                    ScrapyDeprecationWarning,
                    stacklevel=2,
                )
        if not self._slot.scheduler.enqueue_request(request):
            self.signals.send_catch_log(
                signals.request_dropped, request=request, spider=self.spider
            )

    def download(self, request: Request) -> Deferred[Response]:
        """Return a Deferred which fires with a Response as result, only downloader middlewares are applied"""
        warnings.warn(
            "ExecutionEngine.download() is deprecated, use download_async() instead",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )
        return deferred_from_coro(self.download_async(request))

    async def download_async(self, request: Request) -> Response:
        """Return a coroutine which fires with a Response as result.

        .. versionadded:: 2.14

        Only downloader middlewares are applied.

        For a request that you build yourself, prefer :ref:`awaiting it
        <inline-requests>`.
        """
        if self.spider is None:
            raise RuntimeError(f"No open spider to crawl: {request}")
        while True:
            # This also refuses the requests that replace a downloaded request.
            if self._drained():
                raise RuntimeError(f"Cannot download {request}: the spider is closing")
            assert self._slot is not None
            self._slot.add_request(request)
            try:
                response_or_request = await maybe_deferred_to_future(
                    self._download(request, unscheduled=True)
                )
            finally:
                self._slot.remove_request(request)
            if not isinstance(response_or_request, Request):
                return response_or_request
            request = response_or_request

    @inlineCallbacks
    def _download(
        self, request: Request, *, unscheduled: bool = False
    ) -> Generator[Deferred[Any], Any, Response | Request]:
        assert self._slot is not None  # typing
        assert self.spider is not None

        if unscheduled and hasattr(self.downloader, "_add_unscheduled_request"):
            self.downloader._add_unscheduled_request(request)

        # Lets Request.__await__() find this crawler while the downloader
        # middlewares run.
        with _active_crawler_scope(self.crawler):
            try:
                result: Response | Request
                if self._downloader_fetch_needs_spider:
                    result = yield self.downloader.fetch(request, self.spider)
                else:
                    result = yield self.downloader.fetch(request)
                if not isinstance(result, (Response, Request)):
                    raise TypeError(
                        f"Incorrect type: expected Response or Request, got {type(result)}: {result!r}"
                    )
                if isinstance(result, Response):
                    if result.request is None:
                        result.request = request
                    logkws = self.logformatter.crawled(
                        result.request, result, self.spider
                    )
                    if logkws is not None:
                        logger.log(
                            *logformatter_adapter(logkws),
                            extra={"spider": self.spider},
                        )
                    self.signals.send_catch_log(
                        signal=signals.response_received,
                        response=result,
                        request=result.request,
                        spider=self.spider,
                    )
                return result
            finally:
                self._slot.nextcall.schedule()

    def open_spider(
        self, spider: Spider, close_if_idle: bool = True
    ) -> Deferred[None]:  # pragma: no cover
        warnings.warn(
            "ExecutionEngine.open_spider() is deprecated, use open_spider_async() instead",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )
        return deferred_from_coro(self.open_spider_async(close_if_idle=close_if_idle))

    async def open_spider_async(self, *, close_if_idle: bool = True) -> None:
        """Open the spider.

        .. versionadded:: 2.14

        .. versionchanged:: 2.20.0
            In earlier versions, a :exc:`~scrapy.exceptions.CloseSpider`
            exception raised while the spider was opening was re-raised.

        Raises :exc:`RuntimeError` if a spider has already been opened.

        If an exception is raised during opening, the spider is still
        considered open (the engine always transitions to the
        :attr:`EngineState.SPIDER_OPEN` state).

        If the engine is requested to close the spider during opening, that is
        done right after the spider is opened.
        """
        assert self.crawler.spider
        if self._state is EngineState.STOPPED:
            raise RuntimeError(
                f"Cannot open spider {self.crawler.spider.name!r}:"
                f" the engine has already been stopped"
            )
        if self._state is not EngineState.CREATED:
            raise RuntimeError(
                f"No free spider slot when opening {self.crawler.spider.name!r}"
            )
        scheduler = build_from_crawler(self.scheduler_cls, self.crawler)
        self._transition_to(EngineState.SPIDER_OPENING)
        logger.info("Spider opened", extra={"spider": self.crawler.spider})
        self.spider = self.crawler.spider
        nextcall = CallLaterOnce(self._start_scheduled_requests)
        self._slot = _Slot(close_if_idle, nextcall, scheduler)
        try:
            # A component that fails to start can ask for the spider to be closed.
            # The rest of the startup runs anyway, so that components that are
            # started also get stopped, and the request is honored once the spider
            # is open.
            try:
                self._start = await self._scraper.spidermw.process_start()
                if hasattr(scheduler, "open"):
                    await ensure_awaitable(
                        scheduler.open(self.crawler.spider),
                        _warn=global_object_name(scheduler.open),
                    )
                await self._scraper.open_spider_async()
            except CloseSpider as exc:
                await self.close_spider_async(reason=exc.reason, error=exc.error)
            stats = self.crawler.stats
            if argument_is_required(stats.open_spider, "spider"):
                warnings.warn(
                    f"The open_spider() method of {global_object_name(type(stats))} requires a spider argument,"
                    f" this is deprecated and the argument will not be passed in future Scrapy versions.",
                    ScrapyDeprecationWarning,
                    stacklevel=2,
                )
                stats.open_spider(spider=self.crawler.spider)
            else:
                stats.open_spider()
            results = await self.signals.send_catch_log_async(
                signals.spider_opened, spider=self.crawler.spider, dont_log=CloseSpider
            )
            for _, result in results:
                if isinstance(result, CloseSpider):
                    await self.close_spider_async(
                        reason=result.reason, error=result.error
                    )
        finally:
            # Partially open counts as open because we still want to close the
            # components that were opened (close_spider_async() will do that).
            self._transition_to(EngineState.SPIDER_OPEN)
            await self._close_spider_if_pending()

    async def _close_spider_if_pending(self) -> None:
        """Perform a close requested while the spider was opening."""
        if self._pending_close is None:
            return
        reason, error = self._pending_close
        self._pending_close = None
        await self.close_spider_async(reason=reason, error=error)

    def _finish_idle_signal(self, result: Failure | None) -> None:
        self._idle_signal_task = None
        self._idle_signal_marker = None
        if isinstance(result, Failure) and not result.check(
            CancelledError, asyncio.CancelledError
        ):
            logger.error(
                "Error processing spider_idle signal",
                exc_info=failure_to_exc_info(result),
                extra={"spider": self.spider},
            )

    async def _spider_idle(self, marker: object) -> None:
        """
        Called when a spider gets idle, i.e. when there are no remaining requests to download or schedule.
        It can be called multiple times. If a handler for the spider_idle signal raises a DontCloseSpider
        exception, the spider is not closed until the next loop and this function is guaranteed to be called
        (at least) once again. A handler can raise CloseSpider to provide a custom closing reason.
        """
        # The engine must store the dispatch before entering any handlers,
        # even when coroutines start eagerly.
        await sleep(0)
        if not self.running or self.paused or not self.spider_is_idle():
            return
        token = _idle_signal_context.set(marker)
        try:
            assert self.spider is not None  # typing
            expected_ex = (DontCloseSpider, CloseSpider)
            res = await self.signals.send_catch_log_async(
                signals.spider_idle,
                spider=self.spider,
                dont_log=(*expected_ex, CancelledError, asyncio.CancelledError),
            )
            detected_ex = {
                ex: x for _, x in res for ex in expected_ex if isinstance(x, ex)
            }
            if DontCloseSpider in detected_ex:
                return
            if self.running and not self.paused and self.spider_is_idle():
                default_reason = "start_error" if self._start_error else "finished"
                ex = detected_ex.get(
                    CloseSpider,
                    CloseSpider(reason=default_reason, error=self._start_error),
                )
                assert isinstance(ex, CloseSpider)  # typing
                await self.close_spider_async(reason=ex.reason, error=ex.error)
        finally:
            _idle_signal_context.reset(token)

    def close_spider(
        self,
        spider: Spider,
        reason: str = "cancelled",
        mode: _StopMode = "graceful",
    ) -> Deferred[None]:  # pragma: no cover
        warnings.warn(
            "ExecutionEngine.close_spider() is deprecated, use close_spider_async() instead",
            ScrapyDeprecationWarning,
            stacklevel=2,
        )
        return deferred_from_coro(self.close_spider_async(reason=reason, mode=mode))

    async def _fast_stop_downloader(self) -> None:
        if self._downloader_fast_stopped:
            return

        self._downloader_fast_stopped = True
        if not hasattr(self.downloader, "stop"):
            logger.warning(
                f"{type(self.downloader).__qualname__} does not implement "
                f"stop(), so pending downloads cannot be dropped and will be "
                f"finished before the spider closes",
                extra={"spider": self.spider},
            )
            return
        dropped_count = await self.downloader.stop()

        assert self.crawler.stats
        if dropped_count:
            self.crawler.stats.inc_value(
                "downloader/request_dropped_count", dropped_count
            )

        logger.info(
            "Fast shutdown dropped %(count)d downloader requests",
            {"count": dropped_count},
            extra={"spider": self.spider},
        )

    async def _close_downloader(self) -> None:
        if hasattr(self.downloader, "_close_async"):
            await self.downloader._close_async()
        else:
            self.downloader.close()

    # pylint: disable=too-many-statements
    async def close_spider_async(  # noqa: PLR0912, PLR0915
        self,
        *,
        reason: str = "cancelled",
        mode: _StopMode = "graceful",
        error: bool = False,
    ) -> None:
        """Stop the crawl with the specified *reason* and clear all its
        outstanding requests.

        .. versionadded:: 2.14

        *reason* is an arbitrary string; see :stat:`finish_reason` for the
        reasons that built-in components use. *error* is a flag that specifies
        whether the crawl should be considered failed (see the
        :stat:`finish_reason_error` stat). If *mode* is ``"graceful"``, this
        method will wait until the requests that are already in the downloader
        are downloaded and processed; if it's ``"fast"`` they will be dropped.

        If the spider was not opened before, this method raises
        :exc:`RuntimeError`.

        If the spider is still opening, this method completes immediately, and
        the spider will start closing after it finishes opening, with the
        *reason* and *error* of the first such call.

        If the spider is closing or has already been closed, this method
        completes immediately, ignoring *reason* and *error*. If
        ``mode="fast"`` was passed, it will also drop the requests left in the
        downloader.

        .. versionchanged:: 2.20.0
            Previously, calling it while the spider was closing waited for the
            in-flight requests to finish, and calling it after the spider had
            been closed raised :exc:`RuntimeError`.

        Otherwise, this method completes after the spider has been closed and
        the engine has stopped. If :signal:`engine_started` handlers are still
        running at that point, the engine stops once they finish, and this
        method completes without waiting for that.
        """
        mode = _normalize_stop_mode(mode, allow_force=False)
        if self._state is EngineState.CREATED:
            raise RuntimeError("Spider not opened")
        self._stop_mode = _max_stop_mode(self._stop_mode, mode)
        if self._state in (EngineState.STOPPING, EngineState.STOPPED):
            return
        if self._state is EngineState.SPIDER_CLOSING:
            # Waiting until it closes may deadlock (if a handler called in this
            # method calls this method again), but a fast stop can still drop
            # the in-flight downloads that it may be waiting for.
            if self._stop_mode == "fast":
                await self._fast_stop_downloader()
            return
        if self._state is EngineState.SPIDER_OPENING:
            # Waiting until it opens similarly may deadlock.
            # _close_spider_if_pending() will close it at the end of
            # open_spider_async().
            if self._pending_close is None:
                self._pending_close = (reason, error)
            return

        assert self._slot is not None
        assert self.spider is not None
        spider = self.spider
        self._transition_to(EngineState.SPIDER_CLOSING)
        # An idle handler may close the spider itself.
        idle_task = self._idle_signal_task
        closing_from_idle = _idle_signal_context.get() is self._idle_signal_marker
        if idle_task is not None and not closing_from_idle:
            # Twisted can enter shutdown inline while building the signal's
            # DeferredList. Cancel once the dispatch is waiting on that list.
            call_later(0, idle_task.cancel)
        if self._start_request_processing_awaitable is not None:
            if (
                not is_asyncio_available()
                or self._start_request_processing_awaitable
                is not asyncio.current_task()
            ):
                # If using the asyncio loop and this was called from
                # _start_request_processing() itself, we can't cancel it, and
                # it will exit via the self.running check.
                self._start_request_processing_awaitable.cancel()
            self._start_request_processing_awaitable = None

        logger.info(
            "Closing spider (%(reason)s)", {"reason": reason}, extra={"spider": spider}
        )

        if self._stop_mode == "fast":
            await self._fast_stop_downloader()

        try:
            await self._slot.close()
        except Exception:
            logger.exception("Slot close failure", extra={"spider": spider})

        try:
            await self._close_downloader()
        except Exception:
            logger.exception("Downloader close failure", extra={"spider": spider})

        try:
            await self._scraper.close_spider_async()
        except Exception:
            logger.exception("Scraper close failure", extra={"spider": spider})

        if hasattr(self._slot.scheduler, "close"):
            try:
                await ensure_awaitable(
                    self._slot.scheduler.close(reason),
                    _warn=global_object_name(self._slot.scheduler.close),
                )
            except Exception:
                logger.exception("Scheduler close failure", extra={"spider": spider})

        try:
            await self.signals.send_catch_log_async(
                signal=signals.spider_closed,
                spider=spider,
                reason=reason,
                error=error,
            )
        except Exception:
            logger.exception(
                "Error while sending spider_close signal", extra={"spider": spider}
            )

        try:
            stats = self.crawler.stats
            if argument_is_required(stats.close_spider, "spider"):
                warnings.warn(
                    f"The close_spider() method of {global_object_name(type(stats))} requires a spider argument,"
                    f" this is deprecated and the argument will not be passed in future Scrapy versions.",
                    ScrapyDeprecationWarning,
                    stacklevel=2,
                )
                stats.close_spider(spider=self.crawler.spider, reason=reason)
            else:
                stats.close_spider(reason=reason)
        except Exception:
            logger.error("Stats close failure")

        logger.info(
            "Spider closed (%(reason)s)",
            {"reason": reason},
            extra={"spider": spider},
        )

        self._slot = None
        self.spider = None

        if self._spider_closed_callback is not None:
            try:
                await ensure_awaitable(self._spider_closed_callback(spider))
            except Exception:
                logger.error("Error running spider_closed_callback")

        # Stop the engine
        if self._closewait is None:
            # The engine was never started, so there is nothing to stop.
            self._transition_to(EngineState.STOPPED)
            return
        self._transition_to(EngineState.STOPPING)
        if self._sending_engine_started:
            # engine_stopped handlers may undo what engine_started handlers do,
            # so start_async() sends engine_stopped once the latter finish.
            # Waiting for them here would deadlock if one of them awaits this
            # method.
            return
        await self._finish_stop()
        if idle_task is not None and closing_from_idle:
            # Let the handler awaiting this close return before cancelling
            # any idle handlers that are still running.
            call_later(0, idle_task.cancel)

    async def _finish_stop(self) -> None:
        """Send :signal:`engine_stopped` and mark the engine as stopped."""
        assert self._closewait is not None
        await self.signals.send_catch_log_async(signal=signals.engine_stopped)
        # Firing _closewait can resume start_async(), and with it the code
        # awaiting start_async(), before this method continues, so the
        # engine must already be STOPPED when that code checks the state.
        self._transition_to(EngineState.STOPPED)
        self._closewait.callback(None)
