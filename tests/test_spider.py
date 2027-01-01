from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from scrapy.exceptions import ScrapyDeprecationWarning
from scrapy.http import Request, Response, TextResponse, XmlResponse
from scrapy.spiders import CSVFeedSpider, Spider, XMLFeedSpider
from scrapy.utils.python import _collect_asyncgen
from tests import get_testdata
from tests.spiders import RawResponseSpider
from tests.utils.bases.spider import TestSpiderBase
from tests.utils.crawl import crawl_items
from tests.utils.decorators import coroutine_test

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

    from scrapy.selector import Selector
    from tests.mockserver.http import MockServer


class RawFeedSpider(RawResponseSpider):
    content_type = "text/xml"

    async def start(self):
        yield Request(self.raw_url)


async def parse_id_coroutine(
    self: Spider, response: Response, selector: Selector
) -> dict[str, str | None]:
    return {"id": selector.xpath("id/text()").get()}


async def parse_id_async_generator(
    self: Spider, response: Response, selector: Selector
) -> AsyncIterator[dict[str, str | None]]:
    yield {"id": selector.xpath("id/text()").get()}


async def parse_row_coroutine(
    self: Spider, response: Response, row: dict[str, str]
) -> dict[str, str]:
    return row


async def parse_row_async_generator(
    self: Spider, response: Response, row: dict[str, str]
) -> AsyncIterator[dict[str, str]]:
    yield row


class TestSpider(TestSpiderBase):
    spider_class = Spider


class TestXMLFeedSpider(TestSpiderBase):
    spider_class = XMLFeedSpider

    @pytest.mark.parametrize("iterator", ["iternodes", "xml"])
    @coroutine_test
    async def test_register_namespace(self, iterator: str) -> None:
        body = b"""<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns:x="http://www.google.com/schemas/sitemap/0.84"
                xmlns:y="http://www.example.com/schemas/extras/1.0">
        <url><x:loc>http://www.example.com/Special-Offers.html</x:loc><y:updated>2009-08-16</y:updated>
            <other value="bar" y:custom="fuu"/>
        </url>
        <url><loc>http://www.example.com/</loc><y:updated>2009-08-16</y:updated><other value="foo"/></url>
        </urlset>"""
        response = XmlResponse(url="http://example.com/sitemap.xml", body=body)

        class _XMLSpider(self.spider_class):  # type: ignore[name-defined,misc]
            itertag = "url"
            namespaces = (
                ("a", "http://www.google.com/schemas/sitemap/0.84"),
                ("b", "http://www.example.com/schemas/extras/1.0"),
            )

            def parse_node(self, response, selector):
                yield {
                    "loc": selector.xpath("a:loc/text()").getall(),
                    "updated": selector.xpath("b:updated/text()").getall(),
                    "other": selector.xpath("other/@value").getall(),
                    "custom": selector.xpath("other/@b:custom").getall(),
                }

        spider = _XMLSpider("example", iterator=iterator)
        output = await _collect_asyncgen(spider._parse(response))
        assert len(output) == 2
        assert output == [
            {
                "loc": ["http://www.example.com/Special-Offers.html"],
                "updated": ["2009-08-16"],
                "custom": ["fuu"],
                "other": ["bar"],
            },
            {
                "loc": [],
                "updated": ["2009-08-16"],
                "other": ["foo"],
                "custom": [],
            },
        ]

    @pytest.mark.parametrize("feed_iterator", ["iternodes", "xml"])
    @pytest.mark.parametrize(
        ("body", "expected"),
        [
            pytest.param(
                '<items xmlns="urn:products" xmlns:n="urn:other">'
                '<item id="1"/><n:item id="2"/></items>',
                [{"id": "1"}],
                id="prefix-bound-to-another-uri",
            ),
            pytest.param(
                '<items xmlns="urn:products"><item id="1"/><item id="2"/></items>',
                [{"id": "1"}, {"id": "2"}],
                id="default-namespace",
            ),
        ],
    )
    @coroutine_test
    async def test_itertag_prefix_uses_spider_namespace(
        self,
        feed_iterator: str,
        body: str,
        expected: list[dict[str, str]],
        mockserver: MockServer,
    ) -> None:
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            iterator = feed_iterator
            namespaces = [("n", "urn:products")]
            itertag = "n:item"

            def raw_body(self):
                return body

            def parse_node(self, response, selector):
                return {"id": selector.attrib["id"]}

        items, _ = await crawl_items(_Spider, mockserver)
        assert items == expected

    @coroutine_test
    async def test_itertag_prefix_not_in_namespaces(self, mockserver: MockServer):
        # iternodes resolves a prefix the spider does not declare from the
        # document.
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            itertag = "n:item"

            def raw_body(self):
                return (
                    '<items xmlns="urn:products" xmlns:n="urn:other">'
                    '<item id="1"/><n:item id="2"/></items>'
                )

            def parse_node(self, response, selector):
                return {"id": selector.attrib["id"]}

        items, _ = await crawl_items(_Spider, mockserver)
        assert items == [{"id": "2"}]

    @coroutine_test
    async def test_parse_node_uses_parse_item(self, mockserver: MockServer):
        # parse_node falls back to parse_item for backward compatibility.
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            itertag = "item"

            def raw_body(self):
                return "<items><item><id>1</id></item></items>"

            def parse_item(self, response, selector):
                return {"id": selector.xpath("id/text()").get()}

        with pytest.warns(
            ScrapyDeprecationWarning,
            match=r"Defining parse_item\(\) on XMLFeedSpider subclasses",
        ):
            items, _ = await crawl_items(_Spider, mockserver)
        assert items == [{"id": "1"}]

    @coroutine_test
    async def test_parse_node_not_defined(self, mockserver: MockServer):
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            itertag = "item"

            def raw_body(self):
                return "<items><item><id>1</id></item></items>"

        items, crawler = await crawl_items(_Spider, mockserver)
        assert items == []
        assert crawler.stats.get_value("spider_exceptions/NotImplementedError") == 1

    @pytest.mark.parametrize(
        "parse_node", [parse_id_coroutine, parse_id_async_generator]
    )
    @coroutine_test
    async def test_async_parse_node(
        self, parse_node: Callable[..., Any], mockserver: MockServer
    ) -> None:
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            itertag = "item"

            def raw_body(self):
                return "<items><item><id>1</id></item><item><id>2</id></item></items>"

        _Spider.parse_node = parse_node
        items, _ = await crawl_items(_Spider, mockserver)
        assert items == [{"id": "1"}, {"id": "2"}]

    @coroutine_test
    async def test_html_iterator(self, mockserver: MockServer):
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            iterator = "html"
            itertag = "item"
            content_type = "text/html"

            def raw_body(self):
                return (
                    "<html><body><item><id>1</id></item>"
                    "<item><id>2</id></item></body></html>"
                )

            def parse_node(self, response, selector):
                return {"id": selector.xpath("id/text()").get()}

        items, _ = await crawl_items(_Spider, mockserver)
        assert items == [{"id": "1"}, {"id": "2"}]

    @coroutine_test
    async def test_unsupported_iterator(self, mockserver: MockServer):
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            iterator = "unsupported"

            def raw_body(self):
                return "<items><item/></items>"

            def parse_node(self, response, selector):
                return {}

        items, crawler = await crawl_items(_Spider, mockserver)
        assert items == []
        assert crawler.stats.get_value("spider_exceptions/NotSupported") == 1

    @pytest.mark.parametrize("feed_iterator", ["xml", "html"])
    @coroutine_test
    async def test_non_text_response(self, feed_iterator: str, mockserver: MockServer):
        # The xml and html iterators require a text response.
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            content_type = "application/octet-stream"
            iterator = feed_iterator

            def raw_body(self):
                # A binary (non-text) body, so the response is a plain Response.
                return "\x00\x01\x02\x03"

            def parse_node(self, response, selector):
                return {}

        items, crawler = await crawl_items(_Spider, mockserver)
        assert items == []
        assert crawler.stats.get_value("spider_exceptions/ValueError") == 1


class TestCSVFeedSpider(TestSpiderBase):
    spider_class = CSVFeedSpider

    @coroutine_test
    async def test_parse_rows(self) -> None:
        body = get_testdata("feeds", "feed-sample6.csv")
        response = Response("http://example.org/dummy.csv", body=body)

        class _CrawlSpider(self.spider_class):  # type: ignore[name-defined,misc]
            name = "test"
            delimiter = ","
            quotechar = "'"

            def parse_row(self, response, row):
                return row

        spider = _CrawlSpider()
        rows = await _collect_asyncgen(spider.parse_rows(response))
        assert rows[0] == {"id": "1", "name": "alpha", "value": "foobar"}
        assert len(rows) == 4

    @coroutine_test
    async def test_parse(self, mockserver: MockServer):
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            content_type = "text/csv"
            delimiter = ","
            quotechar = "'"

            def raw_body(self):
                return get_testdata("feeds", "feed-sample6.csv").decode()

            def parse_row(self, response, row):
                return row

        items, _ = await crawl_items(_Spider, mockserver)
        assert items[0] == {"id": "1", "name": "alpha", "value": "foobar"}
        assert len(items) == 4

    @pytest.mark.parametrize(
        "parse_row", [parse_row_coroutine, parse_row_async_generator]
    )
    @coroutine_test
    async def test_async_parse_row(
        self, parse_row: Callable[..., Any], mockserver: MockServer
    ) -> None:
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            content_type = "text/csv"

            def raw_body(self):
                return "id\n1\n2\n"

        _Spider.parse_row = parse_row
        items, _ = await crawl_items(_Spider, mockserver)
        assert items == [{"id": "1"}, {"id": "2"}]

    @coroutine_test
    async def test_parse_row_not_defined(self, mockserver: MockServer):
        class _Spider(RawFeedSpider, self.spider_class):  # type: ignore[name-defined,misc]
            content_type = "text/csv"

            def raw_body(self):
                return "id\n1\n"

        items, crawler = await crawl_items(_Spider, mockserver)
        assert items == []
        assert crawler.stats.get_value("spider_exceptions/NotImplementedError") == 1


class TestNoParseMethodSpider:
    spider_class = Spider

    def test_undefined_parse_method(self):
        spider = self.spider_class("example.com")
        text = b"Random text"
        resp = TextResponse(url="http://www.example.com/random_url", body=text)

        exc_msg = "Spider.parse callback is not defined"
        with pytest.raises(NotImplementedError, match=exc_msg):
            spider.parse(resp)
