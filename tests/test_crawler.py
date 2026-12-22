from __future__ import annotations

import asyncio
import gc
import logging
import re
import signal
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, cast
from unittest.mock import MagicMock, patch

import pytest
from twisted.internet.defer import Deferred

import scrapy
from scrapy import Spider
from scrapy.core.engine import EngineState
from scrapy.crawler import AsyncCrawlerProcess, Crawler, CrawlerProcess, CrawlerRunner
from scrapy.exceptions import ScrapyDeprecationWarning
from scrapy.extensions.throttle import AutoThrottle
from scrapy.settings import SETTINGS_PRIORITIES, Settings, default_settings
from scrapy.utils.defer import _DEFER_DELAY, maybe_deferred_to_future
from scrapy.utils.log import (
    _uninstall_scrapy_root_handler,
    configure_logging,
    get_scrapy_root_handler,
)
from scrapy.utils.spider import DefaultSpider
from scrapy.utils.test import get_crawler, get_reactor_settings
from tests.spiders import NoRequestsSpider
from tests.utils import assert_option_is_default
from tests.utils.decorators import coroutine_test

if TYPE_CHECKING:
    from collections.abc import Callable

BASE_SETTINGS: dict[str, Any] = {}


def get_raw_crawler(
    spidercls: type[Spider] | None = None, settings_dict: dict[str, Any] | None = None
) -> Crawler:
    """get_crawler alternative that only calls the __init__ method of the
    crawler."""
    settings = Settings()
    settings.setdict(get_reactor_settings())
    settings.setdict(settings_dict or {})
    return Crawler(spidercls or DefaultSpider, settings)


class TestCrawler:
    def test_populate_spidercls_settings(self) -> None:
        spider_settings: dict[str, Any] = {
            "TEST1": "spider",
            "TEST2": "spider",
        }
        project_settings = {
            **BASE_SETTINGS,
            "TEST1": "project",
            "TEST3": "project",
            **get_reactor_settings(),
        }

        class CustomSettingsSpider(DefaultSpider):
            custom_settings = spider_settings

        settings = Settings()
        settings.setdict(project_settings, priority="project")
        crawler = Crawler(CustomSettingsSpider, settings)
        crawler._apply_settings()

        assert crawler.settings.get("TEST1") == "spider"
        assert crawler.settings.get("TEST2") == "spider"
        assert crawler.settings.get("TEST3") == "project"

        assert not settings.frozen
        assert crawler.settings.frozen

    @pytest.mark.parametrize(
        "attr",
        ["extensions", "logformatter", "request_fingerprinter", "stats"],
    )
    def test_late_attr_before_apply_settings(self, attr: str) -> None:
        crawler = get_raw_crawler(DefaultSpider)
        with pytest.raises(RuntimeError, match=rf"Crawler\.{attr} is not set yet"):
            getattr(crawler, attr)
        crawler._apply_settings()
        assert getattr(crawler, attr) is not None

    @pytest.mark.parametrize(
        "attr",
        ["engine", "extensions", "logformatter", "request_fingerprinter", "stats"],
    )
    def test_late_attr_on_class(self, attr: str) -> None:
        # Introspection tools such as help() read these off the class.
        assert getattr(Crawler, attr) is getattr(Crawler, attr)

    def test_late_attr_engine_before_crawl(self) -> None:
        crawler = get_raw_crawler(DefaultSpider)
        crawler._apply_settings()
        with pytest.raises(RuntimeError, match=r"Crawler\.engine is not set yet"):
            _ = crawler.engine

    @pytest.mark.parametrize(
        ("attr", "setting"),
        [
            ("download_delay", "DOWNLOAD_DELAY"),
            ("max_concurrent_requests", "CONCURRENT_REQUESTS_PER_DOMAIN"),
        ],
    )
    def test_deprecated_spider_attr(self, attr: str, setting: str) -> None:
        crawler = get_raw_crawler(type("_Spider", (DefaultSpider,), {attr: 2}))
        with pytest.warns(
            ScrapyDeprecationWarning,
            match=f"The {attr!r} spider attribute is deprecated. Use the {setting} ",
        ):
            crawler._apply_settings()
        assert crawler.settings.getint(setting) == 2

    @pytest.mark.parametrize(
        ("attr", "setting"),
        [
            ("download_delay", "DOWNLOAD_DELAY"),
            ("max_concurrent_requests", "CONCURRENT_REQUESTS_PER_DOMAIN"),
        ],
    )
    def test_deprecated_spider_attr_ignored(self, attr: str, setting: str) -> None:
        crawler = get_raw_crawler(type("_Spider", (DefaultSpider,), {attr: 2}))
        crawler.settings.set(setting, 3, priority="spider")
        with pytest.warns(
            ScrapyDeprecationWarning,
            match=f"The {attr!r} spider attribute is deprecated. It is also being ",
        ):
            crawler._apply_settings()
        assert crawler.settings.getint(setting) == 3

    @pytest.mark.only_not_asyncio
    def test_non_asyncio_reactor_deprecated(self) -> None:
        with pytest.warns(
            ScrapyDeprecationWarning,
            match="Using a Twisted reactor other than "
            "twisted.internet.asyncioreactor.AsyncioSelectorReactor is deprecated",
        ):
            get_crawler()

    @pytest.mark.parametrize("setting", [None, ""])
    @pytest.mark.only_asyncio
    @pytest.mark.requires_reactor
    def test_twisted_reactor_empty_deprecated(self, setting: str | None) -> None:
        with pytest.warns(
            ScrapyDeprecationWarning,
            match='Setting TWISTED_REACTOR to None or "" is deprecated',
        ) as record:
            get_crawler(settings_dict={"TWISTED_REACTOR": setting})
        assert not any(
            "Using a Twisted reactor other than" in str(w.message) for w in record
        )

    def test_crawler_accepts_dict(self) -> None:
        crawler = get_crawler(DefaultSpider, {"foo": "bar"})
        assert crawler.settings["foo"] == "bar"
        assert_option_is_default(crawler.settings, "RETRY_ENABLED")

    def test_crawler_accepts_None(self) -> None:
        crawler = Crawler(DefaultSpider)
        assert_option_is_default(crawler.settings, "RETRY_ENABLED")

    def test_crawler_rejects_spider_objects(self) -> None:
        with pytest.raises(ValueError, match="spidercls argument must be a class"):
            Crawler(DefaultSpider())  # type: ignore[arg-type]

    @coroutine_test
    async def test_crawler_crawl_twice_seq_unsupported(self) -> None:
        crawler = get_raw_crawler(NoRequestsSpider, BASE_SETTINGS)
        await maybe_deferred_to_future(crawler.crawl())
        with pytest.raises(RuntimeError, match="more than once on the same instance"):
            await maybe_deferred_to_future(crawler.crawl())

    @coroutine_test
    async def test_crawler_crawl_async_twice_seq_unsupported(self) -> None:
        crawler = get_raw_crawler(NoRequestsSpider, BASE_SETTINGS)
        await crawler.crawl_async()
        with pytest.raises(RuntimeError, match="more than once on the same instance"):
            await crawler.crawl_async()

    @coroutine_test
    async def test_crawler_crawl_twice_parallel_unsupported(self) -> None:
        crawler = get_raw_crawler(NoRequestsSpider, BASE_SETTINGS)
        d1 = crawler.crawl()
        d2 = crawler.crawl()
        await maybe_deferred_to_future(d1)
        with pytest.raises(RuntimeError, match="Crawling already taking place"):
            await maybe_deferred_to_future(d2)

    @pytest.mark.only_asyncio
    @coroutine_test
    async def test_crawler_crawl_async_twice_parallel_unsupported(self) -> None:
        crawler = get_raw_crawler(NoRequestsSpider, BASE_SETTINGS)
        t1 = asyncio.create_task(crawler.crawl_async())
        t2 = asyncio.create_task(crawler.crawl_async())
        await t1
        with pytest.raises(RuntimeError, match="Crawling already taking place"):
            await t2

    def test_get_addon(self) -> None:
        class ParentAddon:
            pass

        class TrackingAddon(ParentAddon):
            instances: ClassVar[list[TrackingAddon]] = []

            def __init__(self):
                TrackingAddon.instances.append(self)

            def update_settings(self, settings):
                pass

        settings = {
            **BASE_SETTINGS,
            "ADDONS": {
                TrackingAddon: 0,
            },
        }
        crawler = get_crawler(settings_dict=settings)
        assert len(TrackingAddon.instances) == 1
        expected = TrackingAddon.instances[-1]

        addon = crawler.get_addon(TrackingAddon)
        assert addon == expected

        addon = crawler.get_addon(DefaultSpider)  # type: ignore[assignment]
        assert addon is None

        addon = crawler.get_addon(ParentAddon)
        assert addon == expected

        class ChildAddon(TrackingAddon):
            pass

        addon = crawler.get_addon(ChildAddon)
        assert addon is None

    @coroutine_test
    async def test_get_downloader_middleware(self) -> None:
        class ParentDownloaderMiddleware:
            pass

        class TrackingDownloaderMiddleware(ParentDownloaderMiddleware):
            instances: ClassVar[list[TrackingDownloaderMiddleware]] = []

            def __init__(self):
                TrackingDownloaderMiddleware.instances.append(self)

        class MySpider(Spider):
            name = "myspider"
            cls: ClassVar[type[Any]]
            result: ClassVar[Any]

            @classmethod
            def from_crawler(cls, crawler):
                return cls(crawler=crawler)

            def __init__(self, crawler, **kwargs: Any):
                super().__init__(**kwargs)
                self.crawler = crawler

            async def start(self):
                MySpider.result = crawler.get_downloader_middleware(MySpider.cls)
                return
                yield

        settings = {
            **BASE_SETTINGS,
            "DOWNLOADER_MIDDLEWARES": {
                TrackingDownloaderMiddleware: 0,
            },
        }

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = TrackingDownloaderMiddleware
        await crawler.crawl_async()
        assert len(TrackingDownloaderMiddleware.instances) == 1
        assert MySpider.result == TrackingDownloaderMiddleware.instances[-1]

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = DefaultSpider
        await crawler.crawl_async()
        assert MySpider.result is None

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ParentDownloaderMiddleware
        await crawler.crawl_async()
        assert MySpider.result == TrackingDownloaderMiddleware.instances[-1]

        class ChildDownloaderMiddleware(TrackingDownloaderMiddleware):
            pass

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ChildDownloaderMiddleware
        await crawler.crawl_async()
        assert MySpider.result is None

    def test_get_downloader_middleware_not_crawling(self) -> None:
        crawler = get_raw_crawler(settings_dict=BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            crawler.get_downloader_middleware(DefaultSpider)

    @coroutine_test
    async def test_get_downloader_middleware_no_engine(self) -> None:
        class MySpider(Spider):
            name = "myspider"

            @classmethod
            def from_crawler(cls, crawler):
                crawler.get_downloader_middleware(DefaultSpider)

        crawler = get_raw_crawler(MySpider, BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            await crawler.crawl_async()

    @coroutine_test
    async def test_get_extension(self) -> None:
        class ParentExtension:
            pass

        class TrackingExtension(ParentExtension):
            instances: ClassVar[list[TrackingExtension]] = []

            def __init__(self):
                TrackingExtension.instances.append(self)

        class MySpider(Spider):
            name = "myspider"
            cls: ClassVar[type[Any]]
            result: ClassVar[Any]

            @classmethod
            def from_crawler(cls, crawler):
                return cls(crawler=crawler)

            def __init__(self, crawler, **kwargs: Any):
                super().__init__(**kwargs)
                self.crawler = crawler

            async def start(self):
                MySpider.result = crawler.get_extension(MySpider.cls)
                return
                yield

        settings = {
            **BASE_SETTINGS,
            "EXTENSIONS": {
                TrackingExtension: 0,
            },
        }

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = TrackingExtension
        await crawler.crawl_async()
        assert len(TrackingExtension.instances) == 1
        assert MySpider.result == TrackingExtension.instances[-1]

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = DefaultSpider
        await crawler.crawl_async()
        assert MySpider.result is None

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ParentExtension
        await crawler.crawl_async()
        assert MySpider.result == TrackingExtension.instances[-1]

        class ChildExtension(TrackingExtension):
            pass

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ChildExtension
        await crawler.crawl_async()
        assert MySpider.result is None

    def test_get_extension_not_crawling(self) -> None:
        crawler = get_raw_crawler(settings_dict=BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            crawler.get_extension(DefaultSpider)

    @coroutine_test
    async def test_get_extension_no_engine(self) -> None:
        class MySpider(Spider):
            name = "myspider"

            @classmethod
            def from_crawler(cls, crawler):
                crawler.get_extension(DefaultSpider)

        crawler = get_raw_crawler(MySpider, BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            await crawler.crawl_async()

    @coroutine_test
    async def test_get_item_pipeline(self) -> None:
        class ParentItemPipeline:
            pass

        class TrackingItemPipeline(ParentItemPipeline):
            instances: ClassVar[list[TrackingItemPipeline]] = []

            def __init__(self):
                TrackingItemPipeline.instances.append(self)

        class MySpider(Spider):
            name = "myspider"
            cls: ClassVar[type[Any]]
            result: ClassVar[Any]

            @classmethod
            def from_crawler(cls, crawler):
                return cls(crawler=crawler)

            def __init__(self, crawler, **kwargs: Any):
                super().__init__(**kwargs)
                self.crawler = crawler

            async def start(self):
                MySpider.result = crawler.get_item_pipeline(MySpider.cls)
                return
                yield

        settings = {
            **BASE_SETTINGS,
            "ITEM_PIPELINES": {
                TrackingItemPipeline: 0,
            },
        }

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = TrackingItemPipeline
        await crawler.crawl_async()
        assert len(TrackingItemPipeline.instances) == 1
        assert MySpider.result == TrackingItemPipeline.instances[-1]

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = DefaultSpider
        await crawler.crawl_async()
        assert MySpider.result is None

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ParentItemPipeline
        await crawler.crawl_async()
        assert MySpider.result == TrackingItemPipeline.instances[-1]

        class ChildItemPipeline(TrackingItemPipeline):
            pass

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ChildItemPipeline
        await crawler.crawl_async()
        assert MySpider.result is None

    def test_get_item_pipeline_not_crawling(self) -> None:
        crawler = get_raw_crawler(settings_dict=BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            crawler.get_item_pipeline(DefaultSpider)

    @coroutine_test
    async def test_get_item_pipeline_no_engine(self) -> None:
        class MySpider(Spider):
            name = "myspider"

            @classmethod
            def from_crawler(cls, crawler):
                crawler.get_item_pipeline(DefaultSpider)

        crawler = get_raw_crawler(MySpider, BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            await crawler.crawl_async()

    @coroutine_test
    async def test_get_spider_middleware(self) -> None:
        class ParentSpiderMiddleware:
            pass

        class TrackingSpiderMiddleware(ParentSpiderMiddleware):
            instances: ClassVar[list[TrackingSpiderMiddleware]] = []

            def __init__(self):
                TrackingSpiderMiddleware.instances.append(self)

        class MySpider(Spider):
            name = "myspider"
            cls: ClassVar[type[Any]]
            result: ClassVar[Any]

            @classmethod
            def from_crawler(cls, crawler):
                return cls(crawler=crawler)

            def __init__(self, crawler, **kwargs: Any):
                super().__init__(**kwargs)
                self.crawler = crawler

            async def start(self):
                MySpider.result = crawler.get_spider_middleware(MySpider.cls)
                return
                yield

        settings = {
            **BASE_SETTINGS,
            "SPIDER_MIDDLEWARES": {
                TrackingSpiderMiddleware: 0,
            },
        }

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = TrackingSpiderMiddleware
        await crawler.crawl_async()
        assert len(TrackingSpiderMiddleware.instances) == 1
        assert MySpider.result == TrackingSpiderMiddleware.instances[-1]

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = DefaultSpider
        await crawler.crawl_async()
        assert MySpider.result is None

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ParentSpiderMiddleware
        await crawler.crawl_async()
        assert MySpider.result == TrackingSpiderMiddleware.instances[-1]

        class ChildSpiderMiddleware(TrackingSpiderMiddleware):
            pass

        crawler = get_raw_crawler(MySpider, settings)
        MySpider.cls = ChildSpiderMiddleware
        await crawler.crawl_async()
        assert MySpider.result is None

    def test_get_spider_middleware_not_crawling(self) -> None:
        crawler = get_raw_crawler(settings_dict=BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            crawler.get_spider_middleware(DefaultSpider)

    @coroutine_test
    async def test_get_spider_middleware_no_engine(self) -> None:
        class MySpider(Spider):
            name = "myspider"

            @classmethod
            def from_crawler(cls, crawler):
                crawler.get_spider_middleware(DefaultSpider)

        crawler = get_raw_crawler(MySpider, BASE_SETTINGS)
        with pytest.raises(RuntimeError):
            await crawler.crawl_async()


class TestSpiderSettings:
    def test_spider_custom_settings(self) -> None:
        class MySpider(scrapy.Spider):
            name = "spider"
            custom_settings = {"AUTOTHROTTLE_ENABLED": True}

        crawler = get_crawler(MySpider)
        enabled_exts = [e.__class__ for e in crawler.extensions.middlewares]
        assert AutoThrottle in enabled_exts


class TestCrawlerLogging:
    def test_no_root_handler_installed(self) -> None:
        handler = get_scrapy_root_handler()
        if handler is not None:
            logging.root.removeHandler(handler)

        class MySpider(scrapy.Spider):
            name = "spider"

        get_crawler(MySpider)
        assert get_scrapy_root_handler() is None

    def test_spider_custom_settings_log_levels(self) -> None:
        class MySpider(scrapy.Spider):
            name = "spider"
            custom_settings = {"LOG_LEVELS": {"httpx": "DEBUG"}}

        try:
            configure_logging()
            assert logging.getLogger("httpx").level == logging.WARNING
            get_crawler(MySpider)
            assert logging.getLogger("httpx").level == logging.DEBUG
        finally:
            _uninstall_scrapy_root_handler()
            logging.getLogger("httpx").setLevel(logging.NOTSET)

    @coroutine_test
    async def test_spider_custom_settings_log_level(self, tmp_path: Path) -> None:
        log_file = Path(tmp_path, "log.txt")
        log_file.write_text("previous message\n", encoding="utf-8")

        info_count = None

        class MySpider(scrapy.Spider):
            name = "spider"
            custom_settings = {
                "LOG_LEVEL": "INFO",
                "LOG_FILE": str(log_file),
            }

            async def start(self):
                info_count_start = crawler.stats.get_value("log_count/INFO")
                logging.debug("debug message")  # noqa: LOG015
                logging.info("info message")  # noqa: LOG015
                logging.warning("warning message")  # noqa: LOG015
                logging.error("error message")  # noqa: LOG015
                nonlocal info_count
                info_count = (
                    crawler.stats.get_value("log_count/INFO") - info_count_start
                )
                return
                yield

        try:
            configure_logging()
            handler = get_scrapy_root_handler()
            assert handler is not None
            assert handler.level == logging.DEBUG
            crawler = get_crawler(MySpider)
            handler = get_scrapy_root_handler()
            assert handler is not None
            assert handler.level == logging.INFO
            await crawler.crawl_async()
        finally:
            _uninstall_scrapy_root_handler()

        logged = log_file.read_text(encoding="utf-8")

        assert "previous message" in logged
        assert "debug message" not in logged
        assert "info message" in logged
        assert "warning message" in logged
        assert "error message" in logged
        assert crawler.stats.get_value("log_count/ERROR") == 1
        assert crawler.stats.get_value("log_count/WARNING") == 1
        assert info_count == 1
        assert crawler.stats.get_value("log_count/DEBUG", 0) == 0

    @pytest.mark.only_asyncio
    @pytest.mark.requires_reactor
    @pytest.mark.parametrize("log_in_start", [False, True], ids=["callback", "start"])
    @coroutine_test
    async def test_log_counter_handles_current_crawler(
        self, log_in_start: bool
    ) -> None:
        barrier: Deferred[None] = Deferred()
        counts: dict[str, int] = {}
        opened = 0
        root_level = logging.root.level

        class BaseSpider(scrapy.Spider):
            custom_settings = {
                "LOG_LEVEL": "INFO",
                "EXTENSIONS": {
                    "scrapy.extensions.logstats.LogStats": None,
                    "scrapy.extensions.remote_control.RemoteControl": None,
                    "scrapy.extensions.telnet.TelnetConsole": None,
                },
            }

            @classmethod
            def from_crawler(cls, crawler, *args, **kwargs):
                spider = super().from_crawler(crawler, *args, **kwargs)
                crawler.signals.connect(
                    spider.spider_opened, signal=scrapy.signals.spider_opened
                )
                return spider

            def spider_opened(self, spider) -> None:
                nonlocal opened
                opened += 1
                if opened == 2:
                    barrier.callback(None)

            def count_log(self) -> None:
                count = self.crawler.stats.get_value("log_count/INFO", 0)
                logging.info("info message")  # noqa: LOG015
                counts[self.name] = (
                    self.crawler.stats.get_value("log_count/INFO") - count
                )

            async def start(self):
                if log_in_start:
                    await maybe_deferred_to_future(barrier)
                    self.count_log()
                    return
                    yield
                yield scrapy.Request("data:,test")

            async def parse(self, response):
                await maybe_deferred_to_future(barrier)
                self.count_log()

        class Spider1(BaseSpider):
            name = "spider1"

        class Spider2(BaseSpider):
            name = "spider2"

        try:
            logging.root.setLevel(logging.INFO)
            runner = CrawlerRunner()
            crawl1 = runner.crawl(Spider1)
            crawl2 = runner.crawl(Spider2)
            await maybe_deferred_to_future(crawl1)
            await maybe_deferred_to_future(crawl2)
        finally:
            logging.root.setLevel(root_level)

        assert counts == {"spider1": 1, "spider2": 1}

    def test_spider_custom_settings_log_append(self, tmp_path: Path) -> None:
        log_file = Path(tmp_path, "log.txt")
        log_file.write_text("previous message\n", encoding="utf-8")

        class MySpider(scrapy.Spider):
            name = "spider"
            custom_settings = {
                "LOG_FILE": str(log_file),
                "LOG_FILE_APPEND": False,
            }

        try:
            configure_logging()
            get_crawler(MySpider)
            logging.debug("debug message")  # noqa: LOG015
        finally:
            _uninstall_scrapy_root_handler()

        logged = log_file.read_text(encoding="utf-8")

        assert "previous message" not in logged
        assert "debug message" in logged


class TestAsyncCrawlerProcessReactorlessHelpers:
    """Unit tests for the reactorless shutdown helpers of AsyncCrawlerProcess.

    These cover defensive branches that guard against shutdown races and that
    are not reachable through a full process run.
    """

    @staticmethod
    def _bare_process(
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[AsyncCrawlerProcess, list[Any]]:
        # AsyncCrawlerProcess.__init__ has global side effects (it installs a
        # reactor import hook and an asyncio event loop), so build a bare
        # instance and set only the attributes these helpers read. The shutdown
        # handlers installed by these helpers are recorded for assertions
        # instead of touching the real process-wide signal handlers.
        installed_handlers: list[Any] = []
        monkeypatch.setattr(
            "scrapy.crawler.install_shutdown_handlers",
            lambda handler, *args, **kwargs: installed_handlers.append(handler),
        )
        return AsyncCrawlerProcess.__new__(AsyncCrawlerProcess), installed_handlers

    @staticmethod
    def _run_in_thread(target: Callable[[], None]) -> None:
        # Run target in a dedicated thread so its event loop is not nested
        # inside the event loop that may already be running the test session.
        thread = threading.Thread(target=target)
        thread.start()
        thread.join()

    def test_signal_shutdown_reactorless_without_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, installed_handlers = self._bare_process(monkeypatch)
        process._reactorless_loop = None
        # No loop to schedule the shutdown task on, so it returns early, but it
        # must still escalate the handler so a second signal forces a fast
        # shutdown.
        process._signal_shutdown_reactorless(signal.SIGINT, None)
        assert installed_handlers == [process._signal_fast_shutdown_reactorless]

    def test_signal_kill_reactorless_without_loop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, installed_handlers = self._bare_process(monkeypatch)
        process._reactorless_loop = None
        process._reactorless_main_task = None
        # No loop to cancel the main task on, so it returns early, but it must
        # still ignore any further signals.
        process._signal_kill_reactorless(signal.SIGINT, None)
        assert installed_handlers == [signal.SIG_IGN]

    def test_signal_kill_reactorless_without_main_task(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, installed_handlers = self._bare_process(monkeypatch)
        loop = MagicMock()
        process._reactorless_loop = loop
        process._reactorless_main_task = None
        # No main task to cancel, only the log message is scheduled.
        process._signal_kill_reactorless(signal.SIGINT, None)
        assert installed_handlers == [signal.SIG_IGN]
        loop.call_soon_threadsafe.assert_called_once_with(
            process._log_kill, signal.SIGINT
        )

    def test_signal_shutdown_reactorless_does_not_log_inline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, _ = self._bare_process(monkeypatch)
        loop = MagicMock()
        process._reactorless_loop = loop
        log_calls: list[int] = []
        monkeypatch.setattr(process, "_log_shutdown", log_calls.append)
        # A signal can land while the interrupted code is itself writing to
        # the log stream, so logging from the handler would reenter that
        # write; it must be scheduled on the loop instead of called directly.
        process._signal_shutdown_reactorless(signal.SIGINT, None)
        assert log_calls == []
        loop.call_soon_threadsafe.assert_any_call(process._log_shutdown, signal.SIGINT)

    def test_signal_kill_reactorless_does_not_log_inline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, _ = self._bare_process(monkeypatch)
        loop = MagicMock()
        process._reactorless_loop = loop
        process._reactorless_main_task = MagicMock()
        log_calls: list[int] = []
        monkeypatch.setattr(process, "_log_kill", log_calls.append)
        process._signal_kill_reactorless(signal.SIGINT, None)
        assert log_calls == []
        loop.call_soon_threadsafe.assert_any_call(process._log_kill, signal.SIGINT)
        # The cancellation itself is delayed, giving the log line above a
        # moment to actually reach its output before the process exits.
        loop.call_later.assert_any_call(
            _DEFER_DELAY, process._reactorless_main_task.cancel
        )

    def test_shutdown_reactorless_main_task_already_done(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, _ = self._bare_process(monkeypatch)
        process._stop_after_crawl = False

        async def noop(*args: Any, **kwargs: Any) -> None:
            return None

        monkeypatch.setattr(process, "stop", noop)
        monkeypatch.setattr(process, "join", noop)

        def run() -> None:
            loop = asyncio.new_event_loop()
            try:
                main_task: asyncio.Future[None] = loop.create_future()
                main_task.set_result(None)
                process._reactorless_main_task = main_task
                # The main task is already done, so it is not cancelled.
                loop.run_until_complete(process._shutdown_reactorless(mode="graceful"))
                assert not main_task.cancelled()
            finally:
                loop.close()

        self._run_in_thread(run)

    def test_cancel_all_tasks_logs_task_exception(self) -> None:
        contexts: list[dict[str, Any]] = []
        task_was_cancelled: list[bool] = []

        def run() -> None:
            loop = asyncio.new_event_loop()
            loop.set_exception_handler(lambda _loop, context: contexts.append(context))

            async def fail_on_cancel() -> None:
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    raise RuntimeError("boom")

            try:
                task = loop.create_task(fail_on_cancel())
                # Let the task start and suspend on the sleep so the
                # cancellation is raised inside its body and turned into a
                # RuntimeError rather than cancelling the task cleanly.
                loop.run_until_complete(asyncio.sleep(0))
                AsyncCrawlerProcess._cancel_all_tasks(loop)
                task_was_cancelled.append(task.cancelled())
            finally:
                loop.close()

        self._run_in_thread(run)

        # The task raised instead of being cancelled, so its exception is
        # reported to the loop exception handler.
        assert task_was_cancelled == [False]
        assert any(
            context.get("message")
            == "unhandled exception during AsyncCrawlerProcess shutdown"
            for context in contexts
        )


class TestCrawlerProcessBaseSignalHandlers:
    """Unit tests for the Twisted-reactor shutdown handlers shared by
    CrawlerProcess and AsyncCrawlerProcess.
    """

    @staticmethod
    def _bare_process(
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[CrawlerProcess, list[Any]]:
        installed_handlers: list[Any] = []
        monkeypatch.setattr(
            "scrapy.crawler.install_shutdown_handlers",
            lambda handler, *args, **kwargs: installed_handlers.append(handler),
        )
        return CrawlerProcess.__new__(CrawlerProcess), installed_handlers

    def test_signal_shutdown_does_not_log_inline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, _ = self._bare_process(monkeypatch)
        reactor = MagicMock()
        # No reactor may be installed yet in the test process, so
        # twisted.internet may not have a "reactor" attribute to patch over.
        monkeypatch.setattr("twisted.internet.reactor", reactor, raising=False)
        log_calls: list[int] = []
        monkeypatch.setattr(process, "_log_shutdown", log_calls.append)
        # A signal can land while the interrupted code is itself writing to
        # the log stream, so logging from the handler would reenter that
        # write and raise, aborting the handler before it schedules the
        # graceful stop; it must be scheduled on the reactor instead.
        process._signal_shutdown(signal.SIGINT, None)
        assert log_calls == []
        reactor.callFromThread.assert_any_call(process._log_shutdown, signal.SIGINT)
        reactor.callFromThread.assert_any_call(process._graceful_stop_reactor)

    def test_signal_kill_does_not_log_inline(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        process, _ = self._bare_process(monkeypatch)
        reactor = MagicMock()
        monkeypatch.setattr("twisted.internet.reactor", reactor, raising=False)
        log_calls: list[int] = []
        monkeypatch.setattr(process, "_log_kill", log_calls.append)
        process._signal_kill(signal.SIGINT, None)
        assert log_calls == []
        reactor.callFromThread.assert_any_call(process._log_kill, signal.SIGINT)
        reactor.callLater.assert_any_call(_DEFER_DELAY, process._stop_reactor)


class _AddVersionAddon:
    def update_settings(self, settings: Settings) -> None:
        settings.set("BOT_NAME", "addonbot", priority="addon")
        if settings.getpriority("LOG_VERSIONS") == SETTINGS_PRIORITIES["default"]:
            settings.add_to_list("LOG_VERSIONS", "itemadapter")


@pytest.mark.parametrize(
    ("settings", "bot", "items"),
    [
        ({}, "scrapybot", default_settings.LOG_VERSIONS),
        ({"LOG_VERSIONS": ["itemadapter"]}, "scrapybot", ["itemadapter"]),
        ({"LOG_VERSIONS": []}, "scrapybot", None),
        (
            {"ADDONS": {_AddVersionAddon: 0}},
            "addonbot",
            [*default_settings.LOG_VERSIONS, "itemadapter"],
        ),
        (
            {"ADDONS": {_AddVersionAddon: 0}, "LOG_VERSIONS": ["w3lib"]},
            "addonbot",
            ["w3lib"],
        ),
    ],
)
def test_log_scrapy_info(
    settings: dict[str, Any],
    bot: str,
    items: list[str] | None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("INFO", logger="scrapy.utils.log"):
        get_crawler(settings_dict=settings)
    records = [r for r in caplog.records if r.name == "scrapy.utils.log"]
    assert (
        records[0].getMessage() == f"Scrapy {scrapy.__version__} started (bot: {bot})"
    )
    if not items:
        assert len(records) == 1
        return
    version_string = records[1].getMessage()
    expected_items_pattern = "',\n '".join(
        f"{item}': '[^']+('\n +'[^']+)*" for item in items
    )
    assert re.search(r"^Versions:\n{'" + expected_items_pattern + "'}$", version_string)


@coroutine_test
async def test_deprecated_crawler_stop() -> None:
    crawler = get_crawler(DefaultSpider)
    d = crawler.crawl()
    await maybe_deferred_to_future(d)
    with pytest.warns(
        ScrapyDeprecationWarning, match=r"Crawler.stop\(\) is deprecated"
    ):
        await maybe_deferred_to_future(crawler.stop())


@coroutine_test
async def test_crawler_stop_async_invalid_mode() -> None:
    crawler = get_crawler(DefaultSpider)
    with pytest.raises(ValueError, match=r"Unknown stop mode"):
        await crawler.stop_async(mode="invalid")  # type: ignore[arg-type]


@coroutine_test
async def test_crawler_graceful_stop_created_engine_is_noop() -> None:
    crawler = get_crawler(DefaultSpider)
    crawler.crawling = True

    class DummyEngine:
        state = EngineState.CREATED
        called = False

        async def stop_async(self, *, mode: str = "graceful") -> None:
            self.called = True

    dummy_engine = DummyEngine()
    crawler.engine = dummy_engine  # type: ignore[assignment]

    await crawler.stop_async(mode="graceful")

    assert dummy_engine.called is False


@coroutine_test
async def test_crawler_force_stop_falls_back_to_fast(
    caplog: pytest.LogCaptureFixture,
) -> None:
    crawler = get_crawler(DefaultSpider)

    class DummyEngine:
        state = EngineState.RUNNING
        called_mode: str | None = None

        async def stop_async(self, *, mode: str = "graceful") -> None:
            self.called_mode = mode

    dummy_engine = DummyEngine()
    crawler.engine = dummy_engine  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING):
        await crawler.stop_async(mode="force")

    assert dummy_engine.called_mode == "fast"
    assert "Falling back to fast stop" in caplog.text


@coroutine_test
async def test_crawler_force_stop_uses_force_callback() -> None:
    crawler = get_crawler(DefaultSpider)
    called = False

    def force_stop_callback() -> None:
        nonlocal called
        called = True

    crawler._set_force_stop_callback(force_stop_callback)
    await crawler.stop_async(mode="force")
    assert called


@coroutine_test
async def test_crawler_stop_async_without_engine_is_noop() -> None:
    crawler = get_crawler(DefaultSpider)
    crawler.crawling = True

    await crawler.stop_async(mode="graceful")

    assert crawler.crawling is False


@pytest.mark.requires_reactor
@coroutine_test
async def test_crawler_process_force_stop_via_public_crawler_api() -> None:
    crawler_process = CrawlerProcess({"LOG_INSTALL_ROOT_HANDLER": False})
    called = False

    def stop_reactor(_: Any = None) -> None:
        nonlocal called
        called = True

    crawler_process._stop_reactor = stop_reactor  # type: ignore[method-assign]
    crawler = crawler_process.create_crawler(DefaultSpider)

    await crawler.stop_async(mode="force")

    assert called


@pytest.mark.only_asyncio
@pytest.mark.requires_reactor
@coroutine_test
async def test_async_crawler_process_force_stop_reactor_enabled_via_public_crawler_api() -> (
    None
):
    crawler_process = AsyncCrawlerProcess(
        {"TWISTED_REACTOR_ENABLED": True, "LOG_INSTALL_ROOT_HANDLER": False},
    )
    called = False

    def stop_reactor(_: Any = None) -> None:
        nonlocal called
        called = True

    crawler_process._stop_reactor = stop_reactor  # type: ignore[method-assign]
    crawler = crawler_process.create_crawler(DefaultSpider)

    await crawler.stop_async(mode="force")

    assert called


@pytest.mark.only_asyncio
@coroutine_test
async def test_async_crawler_process_force_stop_reactorless_without_main_task(
    reactor_pytest: str,
) -> None:
    if reactor_pytest != "none":
        pytest.skip("This test is only for --reactor=none")

    crawler_process = AsyncCrawlerProcess(
        {"TWISTED_REACTOR_ENABLED": False, "LOG_INSTALL_ROOT_HANDLER": False},
    )
    assert crawler_process._reactorless_loop is not None
    assert crawler_process._reactorless_main_task is None
    crawler = crawler_process.create_crawler(DefaultSpider)

    await crawler.stop_async(mode="force")


@pytest.mark.only_asyncio
@coroutine_test
async def test_async_crawler_process_force_stop_reactorless_without_loop(
    reactor_pytest: str,
) -> None:
    if reactor_pytest != "none":
        pytest.skip("This test is only for --reactor=none")

    crawler_process = AsyncCrawlerProcess(
        {"TWISTED_REACTOR_ENABLED": False, "LOG_INSTALL_ROOT_HANDLER": False},
    )
    crawler_process._reactorless_loop = None
    crawler_process._reactorless_main_task = None
    crawler = crawler_process.create_crawler(DefaultSpider)

    await crawler.stop_async(mode="force")


def test_async_crawler_process_unstarted_reactorless_loop_closed(
    reactor_pytest: str,
) -> None:
    if reactor_pytest != "none":
        pytest.skip("This test is only for --reactor=none")

    crawler_process = AsyncCrawlerProcess(
        {"TWISTED_REACTOR_ENABLED": False, "LOG_INSTALL_ROOT_HANDLER": False},
    )
    loop = crawler_process._reactorless_loop
    assert loop is not None
    del crawler_process
    gc.collect()
    assert loop.is_closed()


@pytest.mark.only_asyncio
@coroutine_test
async def test_async_crawler_process_force_stop_reactorless_with_task(
    reactor_pytest: str,
) -> None:
    if reactor_pytest != "none":
        pytest.skip("This test is only for --reactor=none")

    crawler_process = AsyncCrawlerProcess(
        {"TWISTED_REACTOR_ENABLED": False, "LOG_INSTALL_ROOT_HANDLER": False},
    )

    class DummyLoop:
        callback = None

        def call_soon_threadsafe(self, callback) -> None:
            self.callback = callback

    class DummyTask:
        called = False

        def cancel(self) -> None:
            self.called = True

    loop = DummyLoop()
    task = DummyTask()
    crawler_process._reactorless_loop = cast("asyncio.AbstractEventLoop", loop)
    crawler_process._reactorless_main_task = cast("asyncio.Future[None]", task)
    crawler = crawler_process.create_crawler(DefaultSpider)

    await crawler.stop_async(mode="force")

    assert loop.callback is not None
    loop.callback()
    assert task.called is True


def test_async_crawler_process_schedule_reactorless_shutdown_without_loop() -> None:
    crawler_process = object.__new__(AsyncCrawlerProcess)
    crawler_process._reactorless_loop = None

    crawler_process._schedule_reactorless_shutdown(
        mode="graceful", signum=signal.SIGINT
    )


def test_async_crawler_process_schedule_reactorless_shutdown_runtime_error() -> None:
    crawler_process = object.__new__(AsyncCrawlerProcess)

    class DummyLoop:
        scheduled = False
        create_task_called = False

        def call_soon_threadsafe(self, callback, *args) -> None:
            self.scheduled = True
            callback(*args)

        def create_task(self, coro) -> None:
            self.create_task_called = True
            raise RuntimeError("event loop is closing")

    class DummyCoro:
        closed = False

        def close(self) -> None:
            self.closed = True

    loop = DummyLoop()
    coro = DummyCoro()
    called_mode: str | None = None

    def shutdown_reactorless(*, mode: str) -> DummyCoro:
        nonlocal called_mode
        called_mode = mode
        return coro

    crawler_process._reactorless_loop = cast("asyncio.AbstractEventLoop", loop)
    with patch.object(
        crawler_process, "_shutdown_reactorless", new=shutdown_reactorless
    ):
        crawler_process._schedule_reactorless_shutdown(
            mode="graceful", signum=signal.SIGINT
        )

    assert called_mode == "graceful"

    assert loop.scheduled
    assert loop.create_task_called
    assert coro.closed
