from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path
from typing import IO, TYPE_CHECKING
from unittest import mock

import pytest
from w3lib.url import file_uri_to_path

from scrapy import Spider
from scrapy.exceptions import NotConfigured
from scrapy.extensions.feedexport import (
    BlockingFeedStorage,
    FeedExporter,
    FTPFeedStorage,
    _strip_uri_credentials,
)
from scrapy.utils.misc import build_from_crawler
from scrapy.utils.test import get_crawler
from tests.spiders import ItemSpider
from tests.utils.decorators import coroutine_test
from tests.utils.feedexport import (
    export_by_format,
    path_to_url,
    printf_escape,
    unique_path,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from scrapy.http import Response
    from tests.mockserver.http import MockServer


class DummyBlockingFeedStorage(BlockingFeedStorage):
    def __init__(self, uri, *args, feed_options=None):
        self.path = Path(file_uri_to_path(uri))

    def _store_in_thread(self, file):
        dirname = self.path.parent
        if dirname and not dirname.exists():
            dirname.mkdir(parents=True)
        with self.path.open("ab") as output_file:
            output_file.write(file.read())

        file.close()


class FailingBlockingFeedStorage(DummyBlockingFeedStorage):
    def _store_in_thread(self, file):
        file.close()
        raise OSError("Cannot store")


@coroutine_test
async def test_stats_file_success(mockserver: MockServer, tmp_path: Path) -> None:
    settings = {
        "FEEDS": {
            printf_escape(path_to_url(str(unique_path(tmp_path)))): {
                "format": "json",
            }
        },
    }
    crawler = get_crawler(ItemSpider, settings)
    await crawler.crawl_async(mockserver=mockserver)
    assert "feedexport/success_count/FileFeedStorage" in crawler.stats.get_stats()
    assert crawler.stats.get_value("feedexport/success_count/FileFeedStorage") == 1


@coroutine_test
async def test_stats_file_failed(mockserver: MockServer, tmp_path: Path) -> None:
    settings = {
        "FEEDS": {
            printf_escape(path_to_url(str(unique_path(tmp_path)))): {
                "format": "json",
            }
        },
    }
    crawler = get_crawler(ItemSpider, settings)

    def store(file: IO[bytes]) -> None:
        file.close()
        raise KeyError("foo")

    with mock.patch(
        "scrapy.extensions.feedexport.FileFeedStorage.store",
        side_effect=store,
    ):
        await crawler.crawl_async(mockserver=mockserver)
    assert "feedexport/failed_count/FileFeedStorage" in crawler.stats.get_stats()
    assert crawler.stats.get_value("feedexport/failed_count/FileFeedStorage") == 1


@coroutine_test
async def test_stats_multiple_file(mockserver: MockServer, tmp_path: Path) -> None:
    settings = {
        "FEEDS": {
            printf_escape(path_to_url(str(unique_path(tmp_path)))): {
                "format": "json",
            },
            "stdout:": {
                "format": "xml",
            },
        },
    }
    crawler = get_crawler(ItemSpider, settings)
    await crawler.crawl_async(mockserver=mockserver)
    assert "feedexport/success_count/FileFeedStorage" in crawler.stats.get_stats()
    assert "feedexport/success_count/StdoutFeedStorage" in crawler.stats.get_stats()
    assert crawler.stats.get_value("feedexport/success_count/FileFeedStorage") == 1
    assert crawler.stats.get_value("feedexport/success_count/StdoutFeedStorage") == 1


@coroutine_test
async def test_multiple_feeds_success_logs_blocking_feed_storage(
    caplog: pytest.LogCaptureFixture, mockserver: MockServer, tmp_path: Path
) -> None:
    settings = {
        "FEEDS": {
            unique_path(tmp_path): {"format": "json"},
            unique_path(tmp_path): {"format": "xml"},
            unique_path(tmp_path): {"format": "csv"},
        },
        "FEED_STORAGES": {"file": DummyBlockingFeedStorage},
    }
    items = [
        {"foo": "bar1", "baz": ""},
        {"foo": "bar2", "baz": "quux"},
    ]
    with caplog.at_level(logging.DEBUG):
        await export_by_format(mockserver, items, settings)

    for fmt in ["json", "xml", "csv"]:
        assert f"Stored {fmt} feed (2 items)" in caplog.text


@coroutine_test
async def test_multiple_feeds_failing_logs_blocking_feed_storage(
    caplog: pytest.LogCaptureFixture, mockserver: MockServer, tmp_path: Path
) -> None:
    settings = {
        "FEEDS": {
            unique_path(tmp_path): {"format": "json"},
            unique_path(tmp_path): {"format": "xml"},
            unique_path(tmp_path): {"format": "csv"},
        },
        "FEED_STORAGES": {"file": FailingBlockingFeedStorage},
    }
    items = [
        {"foo": "bar1", "baz": ""},
        {"foo": "bar2", "baz": "quux"},
    ]
    with caplog.at_level(logging.DEBUG):
        await export_by_format(mockserver, items, settings)

    for fmt in ["json", "xml", "csv"]:
        assert f"Error storing {fmt} feed (2 items)" in caplog.text


class _CredentialTestStorage:
    supported_modes: frozenset[str] = frozenset({"overwrite"})

    def __init__(self, uri: str, *, feed_options: dict[str, object] | None = None):
        self.uri = uri

    def open(self, spider: object) -> IO[bytes]:
        return BytesIO()

    def store(self, file: IO[bytes]) -> None:
        pass


class _ConflictTestStorage(_CredentialTestStorage):
    supported_modes: frozenset[str] = frozenset({"create"})

    def store(self, file: IO[bytes]) -> None:
        raise FileExistsError("already exists")


class _UndeclaredModeTestStorage:
    def __init__(self, uri: str, *, feed_options: dict[str, object] | None = None):
        self.uri = uri

    def open(self, spider: object) -> IO[bytes]:
        return BytesIO()

    def store(self, file: IO[bytes]) -> None:
        pass


@pytest.mark.parametrize(
    ("uri", "expected"),
    [
        ("ftp://user:secret@example.com/out.json", "ftp://example.com/out.json"),
        ("s3://key:secret@example.com/out.json", "s3://example.com/out.json"),
        ("ftp://user@example.com/out.json", "ftp://example.com/out.json"),
        (
            "ftp://user:secret@example.com:%(port)s/out.json",
            "ftp://example.com:%(port)s/out.json",
        ),
        ("ftp://user:secret@/some_path", "ftp:///some_path"),
        ("ftp:///some_path", "ftp:///some_path"),
        (r"C:\tmp\out.json", r"C:\tmp\out.json"),
        ("stdout:", "stdout:"),
    ],
)
def test_strip_uri_credentials(uri: str, expected: str) -> None:
    assert _strip_uri_credentials(uri) == expected


@pytest.mark.parametrize(
    ("uri", "expected_msg"),
    [
        (
            "ftp://user:secret@/some_path",
            "Got a storage URI without a hostname: ftp:///some_path",
        ),
        (
            "ftp:///some_path",
            "Got a storage URI without a hostname: ftp:///some_path",
        ),
    ],
)
def test_ftp_feed_storage_redacts_credentials_in_error(
    uri: str, expected_msg: str
) -> None:
    with pytest.raises(ValueError, match=expected_msg):
        FTPFeedStorage(uri)


class _SingleItemSpider(ItemSpider):
    def parse(self, response: Response) -> Iterator[dict[str, str]]:
        yield {"foo": "bar"}


@coroutine_test
async def test_feed_exporter_redacts_credentials_in_stored_and_conflict_logs(
    caplog: pytest.LogCaptureFixture, mockserver: MockServer
) -> None:
    settings = {
        "FEEDS": {
            "ftp://alice:s3cr3t@example.com/ok.json": {"format": "json"},
            "s3://akid:s3cr3t@example.com/conflict.json": {
                "format": "json",
                "mode": "create",
            },
        },
        "FEED_STORAGES": {
            "ftp": _CredentialTestStorage,
            "s3": _ConflictTestStorage,
        },
    }
    crawler = get_crawler(_SingleItemSpider, settings)
    with caplog.at_level(logging.INFO):
        await crawler.crawl_async(mockserver=mockserver, total=1)

    assert "Stored json feed (1 items) in: ftp://example.com/ok.json" in caplog.text
    assert "Not writing s3://example.com/conflict.json" in caplog.text
    assert "s3cr3t" not in caplog.text
    assert "alice" not in caplog.text
    assert "akid" not in caplog.text


def test_feed_exporter_redacts_credentials_in_validation_logs_and_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Missing placeholder in open_spider
    crawler = get_crawler(
        Spider,
        {
            "FEEDS": {
                "ftp://alice:s3cr3t@example.com/%(missing)s.json": {"format": "json"},
            },
            "FEED_STORAGES": {"ftp": _CredentialTestStorage},
        },
    )
    exporter = build_from_crawler(FeedExporter, crawler)
    spider = Spider(name="test")
    with caplog.at_level(logging.ERROR):
        exporter.open_spider(spider)
    assert "ftp://example.com/%(missing)s.json" in caplog.text
    assert "s3cr3t" not in caplog.text
    assert "alice" not in caplog.text

    # Missing batch placeholder in _settings_are_valid
    caplog.clear()
    batch_crawler = get_crawler(
        Spider,
        {
            "FEEDS": {
                "ftp://alice:s3cr3t@example.com/out.json": {
                    "format": "json",
                    "batch_item_count": 10,
                },
            },
            "FEED_STORAGES": {"ftp": _CredentialTestStorage},
        },
    )
    with caplog.at_level(logging.ERROR), pytest.raises(NotConfigured):
        build_from_crawler(FeedExporter, batch_crawler)
    assert "ftp://example.com/out.json" in caplog.text
    assert "s3cr3t" not in caplog.text

    # Unsupported mode in _check_mode (raised while initializing ExtensionManager)
    with pytest.raises(ValueError, match=r"ftp://example\.com/out\.json") as exc_info:
        get_crawler(
            Spider,
            {
                "FEEDS": {
                    "ftp://alice:s3cr3t@example.com/out.json": {
                        "format": "json",
                        "mode": "append",
                    },
                },
                "FEED_STORAGES": {"ftp": _CredentialTestStorage},
            },
        )
    assert "s3cr3t" not in str(exc_info.value)

    # Undeclared supported_modes warning in _check_storage_mode
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        get_crawler(
            Spider,
            {
                "FEEDS": {
                    "ftp://alice:s3cr3t@example.com/out.json": {
                        "format": "json",
                        "mode": "overwrite",
                    },
                },
                "FEED_STORAGES": {"ftp": _UndeclaredModeTestStorage},
            },
        )
    assert "ftp://example.com/out.json" in caplog.text
    assert "s3cr3t" not in caplog.text
