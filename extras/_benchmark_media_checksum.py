from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import json
import subprocess
import sys
import tempfile
import threading
import time
import tracemalloc
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path

import psutil

from scrapy import Spider, signals
from scrapy.crawler import CrawlerProcess
from scrapy.pipelines import files
from scrapy.utils.defer import ensure_awaitable


async def _original_file_downloaded(self, response, request, info, *, item=None):
    path = self.file_path(request, response=response, info=info, item=item)
    buf = BytesIO(response.body)
    checksum = hashlib.file_digest(buf, self.store.checksum_algorithm).hexdigest()
    buf.seek(0)
    await ensure_awaitable(self.store.persist_file(path, buf, info))
    return checksum


def worker(args):  # pylint: disable=too-many-statements
    if args.variant == "original":
        files.FilesPipeline._file_downloaded = _original_file_downloaded

    expected = hashlib.md5(usedforsecurity=False)
    for _ in range(args.size * 16):
        expected.update(b"x" * 65536)
    checksum = expected.hexdigest()
    metrics = {}
    process = psutil.Process()
    items = []

    class _DelayedStore(files.FSFilesStore):
        active = 0

        async def persist_file(self, path, buf, info, meta=None, headers=None):
            self.active += 1
            metrics["peak_pending_stores"] = max(
                metrics.get("peak_pending_stores", 0), self.active
            )
            try:
                await asyncio.sleep(args.delay)
                super().persist_file(path, buf, info, meta, headers)
            finally:
                self.active -= 1

    class _Spider(Spider):
        name = "media-benchmark"

        async def start(self):
            for i in range(8):
                yield {"file_urls": [f"http://127.0.0.1:{args.port}/{args.size}/{i}"]}

    def opened(spider):
        metrics["rss_start"] = process.memory_info().rss
        metrics["started"] = time.perf_counter()
        if args.trace:
            tracemalloc.start()

    def scraped(item, response, spider):
        assert len(item["files"]) == 1, item
        assert item["files"][0]["checksum"] == checksum
        items.append(item["files"][0])
        if len(items) == 8:
            metrics["finished"] = time.perf_counter()

    def closed(spider, reason):
        metrics["seconds"] = metrics.pop("finished") - metrics.pop("started")
        if sys.platform == "win32":
            metrics["rss_peak"] = process.memory_info().peak_wset
        else:
            resource = importlib.import_module("resource")
            metrics["rss_peak"] = (
                resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
            )
        if args.trace:
            metrics["python_peak"] = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
        assert reason == "finished", reason

    with tempfile.TemporaryDirectory(prefix="scrapy-media-") as output:
        runner = CrawlerProcess(
            {
                "ITEM_PIPELINES": {files.FilesPipeline: 1},
                "FILES_STORE": output,
                "CONCURRENT_REQUESTS": args.concurrency,
                "CONCURRENT_REQUESTS_PER_DOMAIN": args.concurrency,
                "CONCURRENT_ITEMS": args.concurrency,
                "HTTPPROXY_ENABLED": False,
                "LOG_ENABLED": False,
                "REMOTE_CONTROL_ENABLED": False,
                "TELNETCONSOLE_ENABLED": False,
                "DOWNLOAD_TIMEOUT": 10,
                "MEDIA_STORAGES": {"file": _DelayedStore} if args.delay else {},
            }
        )
        crawler = runner.create_crawler(_Spider)
        crawler.signals.connect(opened, signals.spider_opened)
        crawler.signals.connect(scraped, signals.item_scraped)
        crawler.signals.connect(closed, signals.spider_closed)
        runner.crawl(crawler)
        runner.start()
        assert len(items) == 8, crawler.stats.get_stats()
        for item in items:
            path = Path(output, item["path"])
            with path.open("rb") as stream:
                assert hashlib.file_digest(stream, "md5").hexdigest() == checksum
            assert path.stat().st_size == args.size * 1024 * 1024
    metrics.update(
        variant=args.variant,
        size_mib=args.size,
        concurrency=args.concurrency,
        trace=args.trace,
        delay=args.delay,
        files=8,
        mib_per_second=8 * args.size / metrics["seconds"],
    )
    print(json.dumps(metrics), flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--variant", default="optimized")
    parser.add_argument("--size", type=int, default=1)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--port", type=int)
    parser.add_argument("--trace", action="store_true")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--delay", type=float, default=0)
    parser.add_argument("--rounds", type=int, default=1)
    args = parser.parse_args()
    if args.worker:
        worker(args)
        return

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            size = int(self.path.split("/")[1])
            self.send_response(200)
            self.send_header("Content-Length", str(size * 1024 * 1024))
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            for _ in range(size * 16):
                self.wfile.write(b"x" * 65536)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    rows = []
    cases = [(1, 1)] if args.smoke else [(1, 1), (1, 4), (8, 1), (8, 4)]
    if args.delay:
        cases = [(8, 4)]
    try:
        for size, concurrency in cases:
            for repeat in range(args.rounds):
                variants = (
                    ["original", "optimized"]
                    if repeat % 2 == 0
                    else ["optimized", "original"]
                )
                for variant in variants:
                    command = [
                        sys.executable,
                        __file__,
                        "--worker",
                        "--variant",
                        variant,
                        "--size",
                        str(size),
                        "--concurrency",
                        str(concurrency),
                        "--port",
                        str(server.server_port),
                        "--delay",
                        str(args.delay),
                    ]
                    if args.trace:
                        command.append("--trace")
                    result = subprocess.run(  # noqa: S603
                        command, check=False, capture_output=True, text=True, timeout=45
                    )
                    if result.returncode:
                        raise RuntimeError(result.stdout + result.stderr)
                    row = json.loads(result.stdout.strip().splitlines()[-1])
                    rows.append(row)
                    print(json.dumps(row), flush=True)
        suffix = ("_delayed" if args.delay else "") + ("_trace" if args.trace else "")
        Path(f"_media_results_{sys.platform}{suffix}.json").write_text(
            json.dumps(rows, indent=2), encoding="utf-8"
        )
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
