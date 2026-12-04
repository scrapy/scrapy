"""
This module implements the XMLFeedSpider which is the recommended spider to use
for scraping from an XML feed.

See documentation in docs/topics/spiders.rst
"""

from __future__ import annotations

import warnings
from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any, Literal

from scrapy.exceptions import NotSupported, ScrapyDeprecationWarning
from scrapy.http import Response, TextResponse
from scrapy.selector import Selector
from scrapy.spiders import Spider
from scrapy.utils.iterators import csviter, xmliter_lxml
from scrapy.utils.spider import _await_spider_output, iterate_spider_output

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Iterable, Sequence


class _FeedSpider(Spider):
    """Base class for spiders that call a callback for each entry of a feed."""

    def process_results(
        self, response: Response, results: Iterable[Any]
    ) -> Iterable[Any]:
        """Handle *results*, the items and requests returned by the spider for
        *response*, and return them, either unmodified or with changes.

        Override it to perform any last-time processing required before
        returning the results to the framework core, for example setting the
        item IDs.
        """
        return results

    def adapt_response(self, response: Response) -> Response:
        """Handle *response* as soon as it arrives from the spider middleware,
        before the spider starts parsing it, and return a response, which can be
        the same one or a different one.

        Override it to make any changes you want to the feed before parsing it,
        e.g. to its body.
        """
        return response

    async def _parse_entries(
        self,
        response: Response,
        entries: Iterable[Any],
        callback: Callable[[Response, Any], Any],
    ) -> AsyncIterator[Any]:
        """Call *callback* for each of the *entries* of *response*, and yield
        its output after passing it through :meth:`process_results`."""
        for entry in entries:
            output = iterate_spider_output(
                await _await_spider_output(callback(response, entry))
            )
            for result in self.process_results(response, output):
                yield result


class XMLFeedSpider(_FeedSpider):
    """Spider for parsing XML feeds by iterating through them by a certain node
    name.

    The iterator can be chosen from: ``iternodes``, ``xml``, and ``html``. It's
    recommended to use the ``iternodes`` iterator for performance reasons, since
    the ``xml`` and ``html`` iterators generate the whole DOM at once in order to
    parse it. However, using ``html`` as the iterator may be useful when parsing
    XML with bad markup.

    To set the iterator and the tag name, you must define the :attr:`iterator`
    and :attr:`itertag` class attributes.

    .. warning:: Unlike in other spiders, a request without a callback is not
       handled by :meth:`Spider.parse <scrapy.Spider.parse>`. Its response is
       parsed as an XML feed, calling :meth:`parse_node` for each matching node.

       That is the way to have an additional feed parsed as such. If you want
       your own parsing code to run for it instead, set its callback explicitly;
       defining :meth:`~scrapy.Spider.parse` is not enough.
    """

    iterator: Literal["iternodes", "html", "xml"] = "iternodes"
    """The iterator to use. It can be either:

    -   ``'iternodes'`` - a fast iterator based on ``lxml``

    -   ``'html'`` - an iterator which uses :class:`~scrapy.Selector`. Keep in
        mind this uses DOM parsing and must load all DOM in memory which could
        be a problem for big feeds. It also parses the feed with an HTML
        parser, which can silently mangle tags that HTML treats as void
        elements, such as ``<link>``, dropping their content and closing tag.
        Use ``xml`` or ``iternodes`` instead for feeds affected by this.

    -   ``'xml'`` - an iterator which uses :class:`~scrapy.Selector`. Keep in
        mind this uses DOM parsing and must load all DOM in memory which could
        be a problem for big feeds
    """

    itertag: str = "item"
    """Name of the node (or element) to iterate in. Example:

    .. code-block:: python

        itertag = "product"
    """

    namespaces: Sequence[tuple[str, str]] = ()
    """``(prefix, uri)`` tuples defining the namespaces available in that
    document that will be processed with this spider. The ``prefix`` and
    ``uri`` will be used to automatically register namespaces using the
    :meth:`~scrapy.Selector.register_namespace` method.

    You can then specify nodes with namespaces in the :attr:`itertag`
    attribute.

    Example:

    .. code-block:: python

        from scrapy.spiders import XMLFeedSpider


        class YourSpider(XMLFeedSpider):

            namespaces = [("n", "http://www.sitemaps.org/schemas/sitemap/0.9")]
            itertag = "n:url"
            # ...
    """

    def parse_node(self, response: Response, selector: Selector) -> Any:
        """Handle a node of *response* matching :attr:`itertag`, for which
        *selector* is a :class:`~scrapy.Selector`.

        This is a :meth:`spider callback <scrapy.Spider.parse>`. Overriding it
        is mandatory. Otherwise, your spider won't work.
        """
        if hasattr(self, "parse_item"):
            warnings.warn(
                "Defining parse_item() on XMLFeedSpider subclasses is deprecated,"
                " define parse_node() instead.",
                ScrapyDeprecationWarning,
                stacklevel=2,
            )
            return self.parse_item(response, selector)
        raise NotImplementedError

    async def parse_nodes(
        self, response: Response, nodes: Iterable[Selector]
    ) -> AsyncIterator[Any]:
        """This method is called for the nodes matching the provided tag name
        (itertag). Receives the response and an iterable of Selectors.
        """
        async for result in self._parse_entries(response, nodes, self.parse_node):
            yield result

    def _parse(self, response: Response, **kwargs: Any) -> Any:
        response = self.adapt_response(response)
        try:
            node_iterator = _NODE_ITERATORS[self.iterator]
        except KeyError:
            raise NotSupported("Unsupported node iterator") from None
        nodes = node_iterator.iter_nodes(self, response)
        return self.parse_nodes(response, nodes)

    def _register_namespaces(self, selector: Selector) -> None:
        for prefix, uri in self.namespaces:
            selector.register_namespace(prefix, uri)


class _NodeIterator(ABC):
    """Strategy for finding the nodes of a feed that match
    :attr:`XMLFeedSpider.itertag`."""

    @abstractmethod
    def iter_nodes(
        self, spider: XMLFeedSpider, response: Response
    ) -> Iterable[Selector]:
        raise NotImplementedError


class _LxmlNodeIterator(_NodeIterator):
    """Find nodes incrementally, without loading the whole feed into memory."""

    def iter_nodes(
        self, spider: XMLFeedSpider, response: Response
    ) -> Iterable[Selector]:
        for node in xmliter_lxml(response, spider.itertag):
            spider._register_namespaces(node)
            yield node


class _SelectorNodeIterator(_NodeIterator):
    """Find nodes by parsing the whole feed with a :class:`~scrapy.Selector`
    of the specified *selector_type*."""

    def __init__(self, selector_type: Literal["html", "xml"]):
        self._selector_type = selector_type

    def iter_nodes(
        self, spider: XMLFeedSpider, response: Response
    ) -> Iterable[Selector]:
        if not isinstance(response, TextResponse):
            raise ValueError("Response content isn't text")
        selector = Selector(response, type=self._selector_type)
        spider._register_namespaces(selector)
        return selector.xpath(f"//{spider.itertag}")


_NODE_ITERATORS: dict[str, _NodeIterator] = {
    "iternodes": _LxmlNodeIterator(),
    "xml": _SelectorNodeIterator("xml"),
    "html": _SelectorNodeIterator("html"),
}


class CSVFeedSpider(_FeedSpider):
    """Spider for parsing CSV feeds.

    This spider is very similar to :class:`XMLFeedSpider`, except that it
    iterates over rows, instead of nodes. The method that gets called in each
    iteration is :meth:`parse_row`.

    .. warning:: Unlike in other spiders, a request without a callback is not
       handled by :meth:`Spider.parse <scrapy.Spider.parse>`. Its response is
       parsed as a CSV feed, calling :meth:`parse_row` for each row.

       That is the way to have an additional feed parsed as such. If you want
       your own parsing code to run for it instead, set its callback explicitly;
       defining :meth:`~scrapy.Spider.parse` is not enough.
    """

    delimiter: str | None = None
    """Separator character for each field in the CSV file.

    ``None`` means using the default delimiter of the :mod:`csv` module,
    ``','`` (comma).
    """

    quotechar: str | None = None
    """Enclosure character for each field in the CSV file.

    ``None`` means using the default quote character of the :mod:`csv` module,
    ``'"'`` (quotation mark).
    """

    headers: list[str] | None = None
    """Column names in the CSV file."""

    def parse_row(self, response: Response, row: dict[str, str]) -> Any:
        """Handle *row*, a row of *response* as a dict with a key for each
        provided (or detected) header of the CSV file.

        This is a :meth:`spider callback <scrapy.Spider.parse>`. Overriding it
        is mandatory. Otherwise, your spider won't work.
        """
        raise NotImplementedError

    async def parse_rows(self, response: Response) -> AsyncIterator[Any]:
        rows = csviter(response, self.delimiter, self.headers, quotechar=self.quotechar)
        async for result in self._parse_entries(response, rows, self.parse_row):
            yield result

    def _parse(self, response: Response, **kwargs: Any) -> Any:
        response = self.adapt_response(response)
        return self.parse_rows(response)
