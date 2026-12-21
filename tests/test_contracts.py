from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest import TestCase, TextTestResult, TextTestRunner

import pytest
from twisted.python import failure

from scrapy import signals
from scrapy.contracts import Contract, ContractsManager
from scrapy.contracts.default import (
    CallbackKeywordArgumentsContract,
    MetadataContract,
    ReturnsContract,
    ScrapesContract,
    UrlContract,
)
from scrapy.exceptions import ContractFail, ScrapyDeprecationWarning
from scrapy.http import Request, Response
from scrapy.item import Field, Item
from scrapy.spidermiddlewares.httperror import HttpError
from scrapy.spiders import Spider
from scrapy.utils.test import get_crawler
from tests.mockserver.http import MockServer
from tests.utils.decorators import coroutine_test, inline_callbacks_test

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from unittest import TestResult

    from scrapy.http.request import CallbackT


def _request(
    conman: ContractsManager, method: CallbackT, results: TestResult
) -> Request:
    requests = conman.from_method(method, results)
    assert len(requests) == 1
    return requests[0]


def _call(request: Request, response: Any) -> Any:
    assert request.callback
    return request.callback(response, **request.cb_kwargs)


class DemoItem(Item):
    name = Field()
    url = Field()


class ResponseMock:
    url = "http://scrapy.org"


class ResponseMetaMock(ResponseMock):
    meta: Any = None


class TaggedRequest(Request):
    def __init__(self, url, contract_tag=None, **kwargs):
        super().__init__(url, **kwargs)
        self.contract_tag = contract_tag


class CustomSuccessContract(Contract):
    name = "custom_success_contract"

    def adjust_request_args(self, args):
        args["url"] = "http://scrapy.org"
        return args


class CustomFailContract(Contract):
    name = "custom_fail_contract"

    def adjust_request_args(self, args):
        raise TypeError("Error in adjust_request_args")


class CustomTaggedRequestContract(Contract):
    name = "custom_tagged_request"
    request_cls = TaggedRequest

    def adjust_request_args(self, args):
        args["contract_tag"] = "custom"
        args["method"] = "POST"
        return args


class DemoSpider(Spider):
    name = "demo_spider"

    def returns_request(self, response):
        """method which returns request
        @url http://scrapy.org
        @returns requests 1
        """
        return Request("http://scrapy.org", callback=self.returns_item)

    async def returns_request_async(self, response: Response) -> Request:
        """async method which returns request
        @url http://scrapy.org
        @returns requests 1
        """
        return Request("http://scrapy.org", callback=self.returns_item)

    def returns_item(self, response):
        """method which returns item
        @url http://scrapy.org
        @returns items 1 1
        """
        return DemoItem(url=response.url)

    def returns_request_cb_kwargs(self, response, url):
        """method which returns request
        @url https://example.org
        @cb_kwargs {"url": "http://scrapy.org"}
        @returns requests 1
        """
        return Request(url, callback=self.returns_item_cb_kwargs)

    def returns_item_cb_kwargs(self, response, name):
        """method which returns item
        @url http://scrapy.org
        @cb_kwargs {"name": "Scrapy"}
        @returns items 1 1
        """
        return DemoItem(name=name, url=response.url)

    def returns_item_cb_kwargs_error_unexpected_keyword(self, response):
        """method which returns item
        @url http://scrapy.org
        @cb_kwargs {"arg": "value"}
        @returns items 1 1
        """
        return DemoItem(url=response.url)

    def returns_item_cb_kwargs_error_missing_argument(self, response, arg):
        """method which returns item
        @url http://scrapy.org
        @returns items 1 1
        """
        return DemoItem(url=response.url)

    def returns_dict_item(self, response):
        """method which returns item
        @url http://scrapy.org
        @returns items 1 1
        """
        return {"url": response.url}

    def returns_fail(self, response):
        """method which returns item
        @url http://scrapy.org
        @returns items 0 0
        """
        return DemoItem(url=response.url)

    def returns_request_range_fail(self, response):
        """method which returns fewer requests than the expected range
        @url http://scrapy.org
        @returns requests 2 3
        """
        return Request("http://scrapy.org", callback=self.returns_item)

    def yields_item_and_request(self, response):
        """yields one item and one request
        @url http://scrapy.org
        @returns items 1 1
        @scrapes name url
        """
        yield DemoItem(name="test", url=response.url)
        yield Request("http://scrapy.org", callback=self.returns_item)

    async def returns_async_gen(self, response: Response) -> AsyncIterator[DemoItem]:
        """async generator callback
        @url http://scrapy.org
        @returns items 1 1
        """
        yield DemoItem(url=response.url)

    def returns_coroutine(self, response):
        """method which returns a coroutine without being defined with async def
        @url http://scrapy.org
        @returns requests 1
        """
        return self.returns_request_async(response)

    def returns_async_gen_sync(self, response):
        """method which returns an async generator without being defined with async def
        @url http://scrapy.org
        @returns items 1 1
        """
        return self.returns_async_gen(response)

    async def raises_async(self, response):
        """async method which raises an exception
        @url http://scrapy.org
        @returns items 1 1
        """
        raise ValueError("async callback error")

    def returns_dict_fail(self, response):
        """method which returns item
        @url http://scrapy.org
        @returns items 0 0
        """
        return {"url": response.url}

    def scrapes_item_ok(self, response):
        """returns item with name and url
        @url http://scrapy.org
        @returns items 1 1
        @scrapes name url
        """
        return DemoItem(name="test", url=response.url)

    def scrapes_dict_item_ok(self, response):
        """returns item with name and url
        @url http://scrapy.org
        @returns items 1 1
        @scrapes name url
        """
        return {"name": "test", "url": response.url}

    def scrapes_item_fail(self, response):
        """returns item with no name
        @url http://scrapy.org
        @returns items 1 1
        @scrapes name url
        """
        return DemoItem(url=response.url)

    def scrapes_dict_item_fail(self, response):
        """returns item with no name
        @url http://scrapy.org
        @returns items 1 1
        @scrapes name url
        """
        return {"url": response.url}

    def scrapes_multiple_missing_fields(self, response):
        """returns item with no name
        @url http://scrapy.org
        @returns items 1 1
        @scrapes name url
        """
        return {}

    def parse_no_url(self, response):
        """method with no url
        @returns items 1 1
        """

    def custom_tagged_request(self, response):
        """
        @url http://scrapy.org
        @custom_tagged_request
        """

    def invalid_regex(self, response):
        """method with invalid regex
        @ Scrapy is awsome
        """

    def invalid_regex_with_valid_contract(self, response):
        """method with invalid regex
        @ scrapy is awsome
        @url http://scrapy.org
        """

    def returns_request_meta(self, response):
        """method which returns request
        @url https://example.org
        @meta {"cookiejar": "session1"}
        @returns requests 1
        """
        return Request(
            "https://example.org", meta=response.meta, callback=self.returns_item_meta
        )

    def returns_item_meta(self, response):
        """method which returns item
        @url http://scrapy.org
        @meta {"key": "example"}
        @returns items 1 1
        """
        return DemoItem(name="example", url=response.url)

    def returns_error_missing_meta(self, response):
        """method which depends of metadata be defined

        @url http://scrapy.org
        @returns items 1
        """
        key = response.meta["key"]
        yield {key: "value"}

    def returns_multiple_urls(self, response):
        """checked against two sample urls in one batch, and once more in a
        second batch, each batch with its own expectations
        @url http://scrapy.org
        @url http://example.com
        @returns items 1 1

        @url http://scrapy.org
        @returns items 0 0
        """
        return DemoItem(url=response.url)


class CustomContractSuccessSpider(Spider):
    name = "custom_contract_success_spider"

    def parse(self, response):
        """
        @custom_success_contract
        """


class CustomContractFailSpider(Spider):
    name = "custom_contract_fail_spider"

    def parse(self, response):
        """
        @custom_fail_contract
        """


class InheritsDemoSpider(DemoSpider):
    name = "inherits_demo_spider"


class UnregisteredAtLineSpider(Spider):
    """Spider whose docstrings contain ``@`` lines that are not contracts."""

    name = "unregistered_at_line_spider"

    @classmethod
    def update_settings(cls, settings):
        """Docstring with a decorator in a code example:

        .. code-block:: python

            @classmethod
            def update_settings(cls, settings): ...
        """
        super().update_settings(settings)

    def parse(self, response):
        """
        @url http://example.com
        @returns items 1 1

        An unregistered line must not break the registered ones:

            @classmethod
        """
        yield {"name": "test"}


class TestContractsManager:
    contracts = [
        UrlContract,
        CallbackKeywordArgumentsContract,
        MetadataContract,
        ReturnsContract,
        ScrapesContract,
        CustomTaggedRequestContract,
        CustomSuccessContract,
        CustomFailContract,
    ]

    def setup_method(self):
        self.conman = ContractsManager(self.contracts)
        self.results = TextTestResult(  # type: ignore[type-var]
            stream=None, descriptions=False, verbosity=0
        )

    def should_succeed(self) -> None:
        assert not self.results.failures
        assert not self.results.errors

    def should_fail(self) -> None:
        assert self.results.failures
        assert not self.results.errors

    def should_error(self) -> None:
        assert self.results.errors

    def test_contracts(self):
        spider = DemoSpider()

        # extract contracts correctly, as a single batch
        batches = self.conman.extract_contracts(spider.returns_request)
        assert len(batches) == 1
        assert len(batches[0]) == 2
        assert frozenset(type(x) for x in batches[0]) == frozenset(
            [UrlContract, ReturnsContract]
        )

        # returns a request for a valid method
        assert len(self.conman.from_method(spider.returns_request, self.results)) == 1

        # no request for missing url
        assert self.conman.from_method(spider.parse_no_url, self.results) == []

    def test_cb_kwargs(self):
        spider = DemoSpider()
        response = ResponseMock()

        # extract contracts correctly
        (contracts,) = self.conman.extract_contracts(spider.returns_request_cb_kwargs)
        assert len(contracts) == 3
        assert frozenset(type(x) for x in contracts) == frozenset(
            [UrlContract, CallbackKeywordArgumentsContract, ReturnsContract]
        )

        (contracts,) = self.conman.extract_contracts(spider.returns_item_cb_kwargs)
        assert len(contracts) == 3
        assert frozenset(type(x) for x in contracts) == frozenset(
            [UrlContract, CallbackKeywordArgumentsContract, ReturnsContract]
        )

        (contracts,) = self.conman.extract_contracts(
            spider.returns_item_cb_kwargs_error_unexpected_keyword
        )
        assert len(contracts) == 3
        assert frozenset(type(x) for x in contracts) == frozenset(
            [UrlContract, CallbackKeywordArgumentsContract, ReturnsContract]
        )

        (contracts,) = self.conman.extract_contracts(
            spider.returns_item_cb_kwargs_error_missing_argument
        )
        assert len(contracts) == 2
        assert frozenset(type(x) for x in contracts) == frozenset(
            [UrlContract, ReturnsContract]
        )

        # returns_request
        request = _request(self.conman, spider.returns_request_cb_kwargs, self.results)
        _call(request, response)
        self.should_succeed()

        # returns_item
        request = _request(self.conman, spider.returns_item_cb_kwargs, self.results)
        _call(request, response)
        self.should_succeed()

        # returns_item (error, callback doesn't take keyword arguments)
        request = _request(
            self.conman,
            spider.returns_item_cb_kwargs_error_unexpected_keyword,
            self.results,
        )
        _call(request, response)
        self.should_error()

        # returns_item (error, contract doesn't provide keyword arguments)
        request = _request(
            self.conman,
            spider.returns_item_cb_kwargs_error_missing_argument,
            self.results,
        )
        _call(request, response)
        self.should_error()

    def test_meta(self):
        spider = DemoSpider()

        # extract contracts correctly
        (contracts,) = self.conman.extract_contracts(spider.returns_request_meta)
        assert len(contracts) == 3
        assert frozenset(type(x) for x in contracts) == frozenset(
            [UrlContract, MetadataContract, ReturnsContract]
        )

        (contracts,) = self.conman.extract_contracts(spider.returns_item_meta)
        assert len(contracts) == 3
        assert frozenset(type(x) for x in contracts) == frozenset(
            [UrlContract, MetadataContract, ReturnsContract]
        )

        response = ResponseMetaMock()

        # returns_request
        request = _request(self.conman, spider.returns_request_meta, self.results)
        assert request.meta["cookiejar"] == "session1"
        response.meta = request.meta
        _call(request, response)
        assert response.meta["cookiejar"] == "session1"
        self.should_succeed()

        response = ResponseMetaMock()

        # returns_item
        request = _request(self.conman, spider.returns_item_meta, self.results)
        assert request.meta["key"] == "example"
        response.meta = request.meta
        _call(request, response)
        assert response.meta["key"] == "example"
        self.should_succeed()

        response = ResponseMetaMock()

        request = _request(self.conman, spider.returns_error_missing_meta, self.results)
        _call(request, response)
        self.should_error()

    def test_returns(self):
        spider = DemoSpider()
        response = ResponseMock()

        # returns_item
        request = _request(self.conman, spider.returns_item, self.results)
        _call(request, response)
        self.should_succeed()

        # returns_dict_item
        request = _request(self.conman, spider.returns_dict_item, self.results)
        _call(request, response)
        self.should_succeed()

        # returns_request
        request = _request(self.conman, spider.returns_request, self.results)
        _call(request, response)
        self.should_succeed()

        # returns_fail
        request = _request(self.conman, spider.returns_fail, self.results)
        _call(request, response)
        self.should_fail()

        # returns_dict_fail
        request = _request(self.conman, spider.returns_dict_fail, self.results)
        _call(request, response)
        self.should_fail()

    @coroutine_test
    async def test_returns_async(self):
        spider = DemoSpider()
        response = ResponseMock()

        request = _request(self.conman, spider.returns_request_async, self.results)
        await _call(request, response)
        self.should_succeed()

    @coroutine_test
    async def test_returns_async_gen(self):
        spider = DemoSpider()
        response = ResponseMock()

        request = _request(self.conman, spider.returns_async_gen, self.results)
        await _call(request, response)
        self.should_succeed()

    def test_returns_coroutine(self):
        spider = DemoSpider()
        response = ResponseMock()

        request = _request(self.conman, spider.returns_coroutine, self.results)
        _call(request, response)
        self.should_error()

    def test_returns_async_gen_sync(self):
        spider = DemoSpider()
        response = ResponseMock()

        request = _request(self.conman, spider.returns_async_gen_sync, self.results)
        _call(request, response)
        self.should_error()

    @coroutine_test
    async def test_raises_async(self):
        spider = DemoSpider()
        response = ResponseMock()

        request = _request(self.conman, spider.raises_async, self.results)
        await _call(request, response)
        self.should_error()

    def test_returns_invalid_argument_count(self):
        spider = DemoSpider()
        with pytest.raises(ValueError, match="expected 1, 2 or 3, got 0"):
            ReturnsContract(spider.returns_item)
        with pytest.raises(ValueError, match="expected 1, 2 or 3, got 4"):
            ReturnsContract(spider.returns_item, "items", "1", "2", "3")

    def test_returns_default_bounds(self):
        spider = DemoSpider()
        contract = ReturnsContract(spider.returns_item, "items")
        assert contract.min_bound == 1
        assert contract.max_bound == float("inf")

    def test_returns_range_fail(self):
        spider = DemoSpider()
        response = ResponseMock()

        request = _request(self.conman, spider.returns_request_range_fail, self.results)
        _call(request, response)
        self.should_fail()
        assert "expected 2..3" in self.results.failures[-1][-1]

    def test_returns_and_scrapes_ignore_other_types(self):
        spider = DemoSpider()
        response = ResponseMock()

        # @returns and @scrapes only count matching output objects and skip
        # the request that is also yielded.
        request = _request(self.conman, spider.yields_item_and_request, self.results)
        _call(request, response)
        self.should_succeed()

    def test_multiple_urls_and_batches(self):
        spider = DemoSpider()

        # a blank line starts a new batch, and each batch may repeat @url
        batches = self.conman.extract_contracts(spider.returns_multiple_urls)
        assert len(batches) == 2
        assert len(batches[0]) == 3
        assert len(batches[1]) == 2

        requests = self.conman.from_method(spider.returns_multiple_urls, self.results)
        assert sorted(request.url for request in requests) == [
            "http://example.com/",
            "http://scrapy.org/",
            "http://scrapy.org/",
        ]

        for request in requests:
            response = ResponseMock()
            response.url = request.url
            _call(request, response)

        # the first batch expects one item from each of its two urls, and
        # gets it from both; the second batch expects zero items from its
        # url, but gets one, so only that one fails
        assert len(self.results.failures) == 1
        assert not self.results.errors

    def test_testcase_str(self):
        spider = DemoSpider()
        contract = UrlContract(spider.returns_request, "http://scrapy.org")
        assert (
            str(contract.testcase_pre)
            == "[demo_spider] returns_request (@url pre-hook)"
        )

    def test_scrapes(self):
        spider = DemoSpider()
        response = ResponseMock()

        # scrapes_item_ok
        request = _request(self.conman, spider.scrapes_item_ok, self.results)
        _call(request, response)
        self.should_succeed()

        # scrapes_dict_item_ok
        request = _request(self.conman, spider.scrapes_dict_item_ok, self.results)
        _call(request, response)
        self.should_succeed()

        # scrapes_item_fail
        request = _request(self.conman, spider.scrapes_item_fail, self.results)
        _call(request, response)
        self.should_fail()

        # scrapes_dict_item_fail
        request = _request(self.conman, spider.scrapes_dict_item_fail, self.results)
        _call(request, response)
        self.should_fail()

        # scrapes_multiple_missing_fields
        request = _request(
            self.conman, spider.scrapes_multiple_missing_fields, self.results
        )
        _call(request, response)
        self.should_fail()
        message = "ContractFail: Missing fields: name, url"
        assert message in self.results.failures[-1][-1]

    def test_regex(self):
        spider = DemoSpider()
        response = ResponseMock()

        # invalid regex
        assert self.conman.from_method(spider.invalid_regex, self.results) == []

        # invalid regex with valid contract
        request = _request(
            self.conman, spider.invalid_regex_with_valid_contract, self.results
        )
        _call(request, response)
        self.should_succeed()

    def test_unregistered_at_line_is_not_a_tested_method(self):
        # A docstring line starting with @ that does not name a registered
        # contract, e.g. a decorator in a code example, must be ignored.
        tested_methods = self.conman.tested_methods_from_spidercls(
            UnregisteredAtLineSpider
        )
        assert tested_methods == ["parse"]

    def test_unregistered_at_line_is_skipped(self):
        (contracts,) = self.conman.extract_contracts(UnregisteredAtLineSpider().parse)
        assert [type(contract) for contract in contracts] == [
            UrlContract,
            ReturnsContract,
        ]

    def test_unregistered_at_line_does_not_break_checks(self):
        self.conman.from_spider(UnregisteredAtLineSpider(), self.results)
        self.should_succeed()

    def test_custom_contracts(self):
        self.conman.from_spider(CustomContractSuccessSpider(), self.results)
        self.should_succeed()

        self.conman.from_spider(CustomContractFailSpider(), self.results)
        self.should_error()

    def test_errback(self):
        spider = DemoSpider()

        try:
            raise HttpError(Response("http://scrapy.org"), "Ignoring non-200 response")
        except HttpError:
            failure_mock = failure.Failure()

        request = _request(self.conman, spider.returns_request, self.results)
        assert request.errback
        request.errback(failure_mock)

        assert not self.results.failures
        assert self.results.errors

    @inline_callbacks_test
    def test_same_url(self):
        class TestSameUrlSpider(Spider):
            name = "test_same_url"

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.visited = 0

            async def start(self_):  # pylint: disable=no-self-argument
                for item_or_request in self.conman.from_spider(self_, self.results):
                    yield item_or_request

            def parse_first(self, response):
                self.visited += 1
                return DemoItem()

            def parse_second(self, response):
                self.visited += 1
                return DemoItem()

        with MockServer() as mockserver:
            contract_doc = f"@url {mockserver.url('/status?n=200')}"

            TestSameUrlSpider.parse_first.__doc__ = contract_doc
            TestSameUrlSpider.parse_second.__doc__ = contract_doc

            crawler = get_crawler(TestSameUrlSpider)
            yield crawler.crawl()

        assert isinstance(crawler.spider, TestSameUrlSpider)
        assert crawler.spider.visited == 2

    @inline_callbacks_test
    def test_async_callbacks(self):
        class AsyncCallbackSpider(Spider):
            name = "async_callbacks"

            async def start(self_):  # pylint: disable=no-self-argument
                for item_or_request in self.conman.from_spider(self_, self.results):
                    yield item_or_request

            async def parse_coroutine(self, response):
                return DemoItem(name="coroutine", url=response.url)

            async def parse_async_gen(self, response):
                yield DemoItem(name="async gen", url=response.url)

        with MockServer() as mockserver:
            contract_doc = (
                f"@url {mockserver.url('/status?n=200')}\n"
                "@returns items 1 1\n"
                "@scrapes name url"
            )

            AsyncCallbackSpider.parse_coroutine.__doc__ = contract_doc
            AsyncCallbackSpider.parse_async_gen.__doc__ = contract_doc

            crawler = get_crawler(AsyncCallbackSpider)
            yield crawler.crawl()

        self.should_succeed()
        assert self.results.testsRun == 4

    def test_custom_tagged_request_contract(self):
        spider = DemoSpider()
        request = _request(self.conman, spider.custom_tagged_request, self.results)
        assert request.method == "POST"
        assert isinstance(request, TaggedRequest)
        assert request.contract_tag == "custom"

    def test_inherited_contracts(self):
        spider = InheritsDemoSpider()

        requests = self.conman.from_spider(spider, self.results)
        assert requests
        assert any(
            isinstance(request, TaggedRequest) for request in requests if request
        )


class CustomFailContractPreProcess(Contract):
    name = "test_contract"

    def pre_process(self, response):
        raise KeyboardInterrupt("Pre-process exception")


class CustomFailContractPostProcess(Contract):
    name = "test_contract"

    def post_process(self, response):
        raise KeyboardInterrupt("Post-process exception")


class PreProcessSuccessContract(Contract):
    name = "pre_success"

    def pre_process(self, response):
        return


class PreProcessAssertionFailContract(Contract):
    name = "pre_assertion_fail"

    def pre_process(self, response):
        raise AssertionError("pre-process assertion")


class PreProcessErrorContract(Contract):
    name = "pre_error"

    def pre_process(self, response):
        raise ValueError("pre-process error")


class PostProcessSuccessContract(Contract):
    name = "post_success"

    def post_process(self, output):
        return


class PostProcessErrorContract(Contract):
    name = "post_error"

    def post_process(self, output):
        raise ValueError("post-process error")


class _TrackingTestResult(TextTestResult):
    def __init__(self) -> None:
        runner = TextTestRunner(descriptions=False, verbosity=0)
        super().__init__(runner.stream, runner.descriptions, runner.verbosity)
        self.stopped_tests: list[TestCase] = []

    def stopTest(self, test: TestCase) -> None:
        self.stopped_tests.append(test)
        super().stopTest(test)


class TestCustomContractPrePostProcess:
    def setup_method(self):
        self.results = _TrackingTestResult()

    def test_pre_hook_keyboard_interrupt(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = CustomFailContractPreProcess(spider.returns_request)
        conman = ContractsManager([UrlContract, ReturnsContract])

        request = _request(conman, spider.returns_request, self.results)
        contract.add_pre_hook(request, self.results)
        with pytest.raises(KeyboardInterrupt, match="Pre-process exception"):
            _call(request, response)

        assert not self.results.failures
        assert not self.results.errors
        assert self.results.stopped_tests.count(contract.testcase_pre) == 1

    def test_post_hook_keyboard_interrupt(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = CustomFailContractPostProcess(spider.returns_request)
        conman = ContractsManager([UrlContract, ReturnsContract])

        request = _request(conman, spider.returns_request, self.results)
        contract.add_post_hook(request, self.results)
        with pytest.raises(KeyboardInterrupt, match="Post-process exception"):
            _call(request, response)

        assert not self.results.failures
        assert not self.results.errors
        assert self.results.stopped_tests.count(contract.testcase_post) == 1

    def test_pre_hook_success(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = PreProcessSuccessContract(spider.returns_request)
        conman = ContractsManager([UrlContract, ReturnsContract])

        request = _request(conman, spider.returns_request, self.results)
        contract.add_pre_hook(request, self.results)
        _call(request, response)

        assert not self.results.failures
        assert not self.results.errors
        assert self.results.stopped_tests.count(contract.testcase_pre) == 1

    def test_pre_hook_assertion_failure(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = PreProcessAssertionFailContract(spider.returns_request)
        conman = ContractsManager([UrlContract, ReturnsContract])

        request = _request(conman, spider.returns_request, self.results)
        contract.add_pre_hook(request, self.results)
        _call(request, response)

        assert self.results.failures
        assert not self.results.errors
        assert self.results.stopped_tests.count(contract.testcase_pre) == 1

    def test_pre_hook_error(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = PreProcessErrorContract(spider.returns_request)
        conman = ContractsManager([UrlContract, ReturnsContract])

        request = _request(conman, spider.returns_request, self.results)
        contract.add_pre_hook(request, self.results)
        _call(request, response)

        assert self.results.errors
        assert self.results.stopped_tests.count(contract.testcase_pre) == 1

    @coroutine_test
    async def test_pre_hook_async_callback(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = PreProcessSuccessContract(spider.returns_request_async)
        request = Request("http://scrapy.org", callback=spider.returns_request_async)
        contract.add_pre_hook(request, self.results)

        output = await _call(request, response)

        assert len(output) == 1
        assert not self.results.failures
        assert not self.results.errors

    @coroutine_test
    async def test_pre_hook_async_generator(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = PreProcessSuccessContract(spider.returns_async_gen)
        request = Request("http://scrapy.org", callback=spider.returns_async_gen)
        contract.add_pre_hook(request, self.results)

        output = await _call(request, response)

        assert len(output) == 1
        assert not self.results.failures
        assert not self.results.errors

    @coroutine_test
    async def test_post_hook_async_generator(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = PostProcessSuccessContract(spider.returns_async_gen)
        request = Request("http://scrapy.org", callback=spider.returns_async_gen)
        contract.add_post_hook(request, self.results)

        output = await _call(request, response)

        assert len(output) == 1
        assert not self.results.failures
        assert not self.results.errors

    def test_post_hook_error(self):
        spider = DemoSpider()
        response = ResponseMock()
        contract = PostProcessErrorContract(spider.returns_request)
        conman = ContractsManager([UrlContract, ReturnsContract])

        request = _request(conman, spider.returns_request, self.results)
        contract.add_post_hook(request, self.results)
        _call(request, response)

        assert self.results.errors
        assert self.results.stopped_tests.count(contract.testcase_post) == 1


class LegacyHookContract(Contract):
    name = "legacy_hook"

    def add_pre_hook(self, request, results):
        return request


def test_hook_override_deprecation():
    with pytest.warns(ScrapyDeprecationWarning, match="add_pre_hook"):
        ContractsManager([LegacyHookContract])


def test_no_hook_override_deprecation(recwarn):
    ContractsManager([UrlContract, ReturnsContract])
    assert not [w for w in recwarn if w.category is ScrapyDeprecationWarning]


class PreProcessContractFailContract(Contract):
    name = "pre_contract_fail"

    def pre_process(self, response):
        raise ContractFail("pre-process contract fail")


class SignalContractSpider(Spider):
    name = "signal_contract"

    def parse_success(self, response):
        """
        @url http://example.com
        @pre_success
        """

    def parse_assertion(self, response):
        """
        @url http://example.com
        @pre_assertion_fail
        """

    def parse_contract_fail(self, response):
        """
        @url http://example.com
        @pre_contract_fail
        """

    def parse_error(self, response):
        """
        @url http://example.com
        @pre_error
        """

    def parse_post_error(self, response):
        """
        @url http://example.com
        @post_error
        """
        return {"ok": True}

    @classmethod
    def parse_classmethod(cls, response):
        """
        @url http://example.com
        @pre_assertion_fail
        """


class TestContractFailedSignal:
    contracts = [
        UrlContract,
        PreProcessSuccessContract,
        PreProcessAssertionFailContract,
        PreProcessContractFailContract,
        PreProcessErrorContract,
        PostProcessErrorContract,
    ]

    def setup_method(self) -> None:
        self.conman = ContractsManager(self.contracts)
        self.results = TextTestResult(  # type: ignore[type-var]
            stream=None, descriptions=False, verbosity=0
        )
        self.crawler = get_crawler(SignalContractSpider)
        self.spider = SignalContractSpider.from_crawler(self.crawler)
        self.events: list[tuple[Any, Any]] = []
        self.crawler.signals.connect(
            self.on_contract_failed,
            signal=signals.contract_failed,
            weak=False,
        )

    def on_contract_failed(self, spider: Spider, failure: Any) -> None:
        self.events.append((spider, failure))

    def _run(self, method_name: str) -> None:
        requests = self.conman.from_spider(self.spider, self.results)
        matches = [
            request
            for request in requests
            if request.callback is not None and request.callback.__name__ == method_name
        ]
        assert len(matches) == 1
        _call(matches[0], Response("http://example.com"))

    def test_assertion_failure_emits_signal(self) -> None:
        self._run("parse_assertion")

        assert len(self.events) == 1
        spider, fail = self.events[0]
        assert spider is self.spider
        assert fail.check(AssertionError)
        assert len(self.results.failures) == 1
        assert not self.results.errors
        assert self.results.testsRun == 1

    def test_contract_fail_emits_signal(self) -> None:
        self._run("parse_contract_fail")

        assert len(self.events) == 1
        spider, fail = self.events[0]
        assert spider is self.spider
        assert fail.check(ContractFail)
        assert fail.check(AssertionError)
        assert len(self.results.failures) == 1
        assert not self.results.errors

    def test_other_exception_emits_signal(self) -> None:
        self._run("parse_error")

        assert len(self.events) == 1
        spider, fail = self.events[0]
        assert spider is self.spider
        assert fail.check(ValueError)
        assert not self.results.failures
        assert len(self.results.errors) == 1
        assert self.results.testsRun == 1

    def test_post_process_exception_emits_signal(self) -> None:
        self._run("parse_post_error")

        assert len(self.events) == 1
        spider, fail = self.events[0]
        assert spider is self.spider
        assert fail.check(ValueError)
        assert len(self.results.errors) == 1

    def test_success_does_not_emit_signal(self) -> None:
        self._run("parse_success")

        assert self.events == []
        assert not self.results.failures
        assert not self.results.errors
        assert self.results.testsRun == 1

    def test_classmethod_callback_uses_spider_instance(self) -> None:
        self._run("parse_classmethod")

        assert len(self.events) == 1
        spider, fail = self.events[0]
        assert spider is self.spider
        assert fail.check(AssertionError)
        assert len(self.results.failures) == 1
