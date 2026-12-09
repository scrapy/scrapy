from __future__ import annotations

from datetime import UTC, datetime
from threading import Lock
from typing import TYPE_CHECKING, Any

import pytest

from scrapy import signals
from scrapy.exceptions import NotConfigured, ScrapyDeprecationWarning
from scrapy.extensions.spiderstate import SpiderState
from scrapy.spiders import Spider
from scrapy.utils.misc import build_from_crawler
from scrapy.utils.test import get_crawler
from tests.utils.decorators import coroutine_test

if TYPE_CHECKING:
    from pathlib import Path


def test_deprecated_methods(tmp_path: Path) -> None:
    crawler = get_crawler(Spider, {"JOBDIR": str(tmp_path)})
    ss = build_from_crawler(SpiderState, crawler)
    spider = Spider(name="default")
    with pytest.warns(ScrapyDeprecationWarning, match="spider_opened"):
        ss.spider_opened(spider)
    with pytest.warns(ScrapyDeprecationWarning, match="spider_closed"):
        ss.spider_closed(spider)


def test_not_configured() -> None:
    crawler = get_crawler(Spider)
    with pytest.raises(NotConfigured):
        build_from_crawler(SpiderState, crawler)


@coroutine_test
async def test_store_load(tmp_path: Path) -> None:
    jobdir = str(tmp_path)
    spider = Spider(name="default")
    dt = datetime.now(tz=UTC)

    crawler = get_crawler(Spider, {"JOBDIR": jobdir})
    ss = build_from_crawler(SpiderState, crawler)
    await ss._spider_opened(spider)
    assert hasattr(spider, "state")
    spider.state["one"] = 1
    spider.state["dt"] = dt
    await ss._spider_closed(spider)

    spider2 = Spider(name="default")
    crawler2 = get_crawler(Spider, {"JOBDIR": jobdir})
    ss2 = build_from_crawler(SpiderState, crawler2)
    await ss2._spider_opened(spider2)
    assert hasattr(spider2, "state")
    assert spider2.state == {"one": 1, "dt": dt}
    await ss2._spider_closed(spider2)


@coroutine_test
async def test_spider_state_loaded_signal_fires(tmp_path: Path) -> None:
    crawler = get_crawler(Spider, {"JOBDIR": str(tmp_path)})
    ss = build_from_crawler(SpiderState, crawler)

    received: list[dict[str, Any]] = []

    def on_loaded(state: dict[str, Any]) -> None:
        received.append(dict(state))

    crawler.signals.connect(on_loaded, signal=signals.spider_state_loaded, weak=False)

    spider = Spider(name="default")
    await ss._spider_opened(spider)

    assert received == [{}]
    assert spider.state == {}


@coroutine_test
async def test_spider_state_saving_signal_fires(tmp_path: Path) -> None:
    crawler = get_crawler(Spider, {"JOBDIR": str(tmp_path)})
    ss = build_from_crawler(SpiderState, crawler)

    spider = Spider(name="default")
    await ss._spider_opened(spider)
    spider.state["key"] = "value"

    saving_calls: list[dict[str, Any]] = []

    def on_saving(state: dict[str, Any]) -> None:
        saving_calls.append(dict(state))

    crawler.signals.connect(on_saving, signal=signals.spider_state_saving, weak=False)
    await ss._spider_closed(spider)

    assert saving_calls == [{"key": "value"}]


@coroutine_test
async def test_persist_state_failure_preserves_previous_state(tmp_path: Path) -> None:
    """Test that a serialization failure does not truncate the previous state file."""
    jobdir = str(tmp_path)
    state_file = tmp_path / "spider.state"

    # Initial successful save
    crawler = get_crawler(Spider, {"JOBDIR": jobdir})
    ss = build_from_crawler(SpiderState, crawler)
    spider = Spider(name="default")
    await ss._spider_opened(spider)
    spider.state = {"last_page": 250}
    await ss._spider_closed(spider)

    # Verify initial state was saved
    import pickle
    assert pickle.loads(state_file.read_bytes()) == {"last_page": 250}
    assert state_file.stat().st_size > 0

    # Now attempt to save an unpickleable state
    spider2 = Spider(name="default")
    crawler2 = get_crawler(Spider, {"JOBDIR": jobdir})
    ss2 = build_from_crawler(SpiderState, crawler2)
    await ss2._spider_opened(spider2)
    spider2.state = {"last_page": 500, "lock": Lock()}  # Lock is not pickleable

    # This should raise a TypeError
    with pytest.raises(TypeError, match="cannot pickle"):
        await ss2._spider_closed(spider2)

    # The previous state should still be intact
    assert state_file.stat().st_size > 0
    recovered = pickle.loads(state_file.read_bytes())
    assert recovered == {"last_page": 250}

    # New spider should be able to load the old state
    spider3 = Spider(name="default")
    crawler3 = get_crawler(Spider, {"JOBDIR": jobdir})
    ss3 = build_from_crawler(SpiderState, crawler3)
    await ss3._spider_opened(spider3)
    assert spider3.state == {"last_page": 250}
