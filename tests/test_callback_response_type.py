from __future__ import annotations

import functools
from typing import TYPE_CHECKING, Annotated, Any, cast

import pytest

from scrapy import Request, Spider
from scrapy.core._scraper import Scraper
from scrapy.http import HtmlResponse, Response, TextResponse
from scrapy.spiders import CrawlSpider
from scrapy.utils.test import get_crawler
from tests.utils.decorators import coroutine_test

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    class MissingResponse(Response): ...


def _ok() -> list[str]:
    return ["ok"]


def parse_text(response: TextResponse) -> list[str]:
    return _ok()


def parse_any_response(response: Response) -> list[str]:
    return _ok()


def parse_text_or_none(response: TextResponse | None) -> list[str]:
    return _ok()


def parse_union(response: TextResponse | HtmlResponse) -> list[str]:
    return _ok()


def parse_annotated(response: Annotated[TextResponse, "metadata"]) -> list[str]:
    return _ok()


def parse_any(response: Any) -> list[str]:
    return _ok()


def parse_no_annotation(response) -> list[str]:
    return _ok()


def parse_not_response(response: int) -> list[str]:
    return _ok()


def parse_unresolved(response: MissingResponse) -> list[str]:
    return _ok()


async def parse_async(response: TextResponse) -> list[str]:
    return _ok()


def parse_with_kwarg(response: TextResponse, *, suffix: str) -> list[str]:
    return [suffix]


class CallableParser:
    def __init__(self) -> None:
        self.called = False

    def __call__(self, response: TextResponse) -> list[str]:
        self.called = True
        return _ok()


class TextParseSpider(Spider):
    name = "text_parse"
    called = False

    def parse(self, response: TextResponse) -> list[str]:  # type: ignore[override]
        self.called = True
        return _ok()


class RuleSpider(CrawlSpider):
    name = "rule_spider"
    called = False

    def parse_item(self, response: TextResponse) -> list[str]:
        self.called = True
        return _ok()


def _make_scraper(spidercls: type[Spider] = TextParseSpider) -> Scraper:
    crawler = get_crawler(spidercls)
    crawler.spider = crawler._create_spider()
    return Scraper(crawler)


def _plain_response() -> Response:
    return Response("data:,", body=b"binary")


def _text_response() -> TextResponse:
    return TextResponse("data:,", body=b"text", encoding="utf-8")


def _html_response() -> HtmlResponse:
    return HtmlResponse("data:,", body=b"<p>html</p>", encoding="utf-8")


@pytest.mark.parametrize(
    ("callback", "response_factory", "expected"),
    [
        pytest.param(parse_text, _text_response, ["ok"], id="text"),
        pytest.param(parse_text, _html_response, ["ok"], id="text-subclass"),
        pytest.param(parse_any_response, _plain_response, ["ok"], id="response"),
        pytest.param(parse_text_or_none, _text_response, ["ok"], id="optional-text"),
        pytest.param(parse_union, _html_response, ["ok"], id="union"),
        pytest.param(parse_annotated, _text_response, ["ok"], id="annotated"),
        pytest.param(parse_any, _plain_response, ["ok"], id="any"),
        pytest.param(parse_no_annotation, _plain_response, ["ok"], id="unannotated"),
        pytest.param(parse_not_response, _plain_response, ["ok"], id="non-response"),
        pytest.param(parse_unresolved, _plain_response, ["ok"], id="unresolved"),
        pytest.param(parse_async, _text_response, ["ok"], id="async"),
        pytest.param(
            functools.partial(parse_with_kwarg, suffix="ok"),
            _text_response,
            ["ok"],
            id="partial",
        ),
        pytest.param(CallableParser(), _text_response, ["ok"], id="callable-object"),
    ],
)
@coroutine_test
async def test_callback_response_type_accepted(
    callback: Callable[..., Any],
    response_factory: Callable[[], Response],
    expected: list[str],
) -> None:
    scraper = _make_scraper()
    request = Request("data:,", callback=callback)
    output = await scraper.call_spider_async(response_factory(), request)
    assert list(cast("Iterable[Any]", output)) == expected


@pytest.mark.parametrize(
    ("callback", "response_factory", "match"),
    [
        pytest.param(
            parse_text,
            _plain_response,
            "parse_text expected a response of type TextResponse, got Response",
            id="text",
        ),
        pytest.param(
            parse_text,
            lambda: Response("data:,", body=b""),
            "expected a response of type TextResponse, got Response",
            id="text-plain",
        ),
        pytest.param(
            parse_text_or_none,
            _plain_response,
            "expected a response of type TextResponse, got Response",
            id="optional-text",
        ),
        pytest.param(
            parse_union,
            _plain_response,
            "expected a response of type TextResponse or HtmlResponse, got Response",
            id="union",
        ),
        pytest.param(
            parse_annotated,
            _plain_response,
            "expected a response of type TextResponse, got Response",
            id="annotated",
        ),
        pytest.param(
            parse_async,
            _plain_response,
            "expected a response of type TextResponse, got Response",
            id="async",
        ),
        pytest.param(
            functools.partial(parse_with_kwarg, suffix="ok"),
            _plain_response,
            "expected a response of type TextResponse, got Response",
            id="partial",
        ),
    ],
)
@coroutine_test
async def test_callback_response_type_mismatch(
    callback: Callable[..., Any],
    response_factory: Callable[[], Response],
    match: str,
) -> None:
    scraper = _make_scraper()
    request = Request("data:,", callback=callback)
    with pytest.raises(TypeError, match=match):
        await scraper.call_spider_async(response_factory(), request)


@coroutine_test
async def test_callable_object_is_not_called_on_mismatch() -> None:
    callback = CallableParser()
    scraper = _make_scraper()
    request = Request("data:,", callback=cast("Callable[..., Any]", callback))
    with pytest.raises(TypeError, match=r"CallableParser\.__call__"):
        await scraper.call_spider_async(_plain_response(), request)
    assert not callback.called


@coroutine_test
async def test_default_parse_annotation_is_checked() -> None:
    scraper = _make_scraper(TextParseSpider)
    spider = cast("TextParseSpider", scraper.crawler.spider)
    with pytest.raises(
        TypeError,
        match=r"TextParseSpider\.parse expected a response of type TextResponse",
    ):
        await scraper.call_spider_async(_plain_response(), Request("data:,"))
    assert not spider.called


@coroutine_test
async def test_crawl_spider_rule_callback_annotation_is_checked() -> None:
    spider = RuleSpider()
    with pytest.raises(
        TypeError,
        match=r"RuleSpider\.parse_item expected a response of type TextResponse",
    ):
        async for _ in spider.parse_with_rules(
            _plain_response(),
            cast("Callable[..., Any]", spider.parse_item),
            {},
            follow=False,
        ):
            pass
    assert not spider.called


@coroutine_test
async def test_crawl_spider_rule_callback_accepts_matching_response() -> None:
    spider = RuleSpider()
    results = [
        item
        async for item in spider.parse_with_rules(
            _html_response(),
            cast("Callable[..., Any]", spider.parse_item),
            {},
            follow=False,
        )
    ]
    assert results == ["ok"]
    assert spider.called


def parse_without_arguments() -> list[str]:
    return _ok()


@coroutine_test
async def test_other_callable_shapes_are_not_broken() -> None:
    scraper = _make_scraper()

    output = await scraper.call_spider_async(
        _plain_response(), Request("data:,", callback=print)
    )
    assert list(cast("Iterable[Any]", output)) == []

    with pytest.raises(TypeError, match="positional arguments"):
        await scraper.call_spider_async(
            _plain_response(),
            Request(
                "data:,",
                callback=cast("Callable[..., Any]", parse_without_arguments),
            ),
        )

    with pytest.raises(TypeError, match="not iterable"):
        await scraper.call_spider_async(
            _plain_response(),
            Request("data:,", callback=cast("Callable[..., Any]", dict)),
        )
