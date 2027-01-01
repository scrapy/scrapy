"""
Images Pipeline

See documentation in topics/media-pipeline.rst
"""

from __future__ import annotations

import functools
import hashlib
import warnings
from contextlib import suppress
from io import BytesIO
from typing import TYPE_CHECKING, Any, ClassVar, Self

from itemadapter import ItemAdapter

from scrapy.exceptions import NotConfigured, ScrapyDeprecationWarning
from scrapy.http import Request, Response
from scrapy.http.request import NO_CALLBACK
from scrapy.pipelines.files import FilesPipeline, _checksum_algorithm
from scrapy.pipelines.media import FileException
from scrapy.utils.defer import ensure_awaitable
from scrapy.utils.python import get_func_args_dict

if TYPE_CHECKING:
    from collections.abc import Iterator
    from os import PathLike

    from PIL import Image

    from scrapy.crawler import Crawler
    from scrapy.pipelines.media import FileInfoOrError, MediaPipeline


class ImageException(FileException):
    """General image error exception"""


class ImagesPipeline(FilesPipeline):
    """Pipeline that implements the handling logic specific to images."""

    MEDIA_NAME: str = "image"

    # Uppercase attributes kept for backward compatibility with code that subclasses
    # ImagesPipeline. They may be overridden by settings.
    MIN_WIDTH: int = 0
    MIN_HEIGHT: int = 0
    EXPIRES: int = 90
    THUMBS: ClassVar[dict[str, tuple[int, int]]] = {}
    PRESERVE_FORMAT: bool = False
    DEFAULT_IMAGES_URLS_FIELD = "image_urls"
    DEFAULT_IMAGES_RESULT_FIELD = "images"

    def __init__(
        self,
        store_uri: str | PathLike[str],
        download_func: None = None,
        *,
        crawler: Crawler,
    ):
        if download_func is not None:  # pragma: no cover
            warnings.warn(
                "The download_func argument of ImagesPipeline.__init__() is ignored"
                " and will be removed in a future Scrapy version.",
                category=ScrapyDeprecationWarning,
                stacklevel=2,
            )

        try:
            from PIL import Image, ImageOps  # noqa: PLC0415

            self._Image = Image
            self._ImageOps = ImageOps
        except ImportError:
            raise NotConfigured(
                "ImagesPipeline requires the Scrapy[images] extra to be installed"
            ) from None

        super().__init__(store_uri, crawler=crawler)

        settings = crawler.settings
        resolve = functools.partial(
            self._key_for_pipe,
            base_class_name="ImagesPipeline",
            settings=settings,
        )
        self.store.checksum_algorithm = _checksum_algorithm(
            settings, resolve("IMAGES_CHECKSUM_ALGORITHM")
        )
        self.expires: float = settings.getfloat(resolve("IMAGES_EXPIRES"), self.EXPIRES)

        if not hasattr(self, "IMAGES_RESULT_FIELD"):
            self.IMAGES_RESULT_FIELD: str = self.DEFAULT_IMAGES_RESULT_FIELD
        if not hasattr(self, "IMAGES_URLS_FIELD"):
            self.IMAGES_URLS_FIELD: str = self.DEFAULT_IMAGES_URLS_FIELD

        self.images_urls_field: str = settings.get(
            resolve("IMAGES_URLS_FIELD"), self.IMAGES_URLS_FIELD
        )
        self.images_result_field: str = settings.get(
            resolve("IMAGES_RESULT_FIELD"), self.IMAGES_RESULT_FIELD
        )
        self.min_width: int = settings.getint(
            resolve("IMAGES_MIN_WIDTH"), self.MIN_WIDTH
        )
        self.min_height: int = settings.getint(
            resolve("IMAGES_MIN_HEIGHT"), self.MIN_HEIGHT
        )
        self.thumbs: dict[str, tuple[int, int]] = settings.get(
            resolve("IMAGES_THUMBS"), self.THUMBS
        )
        self.preserve_format: bool = settings.getbool(
            resolve("IMAGES_PRESERVE_FORMAT"), self.PRESERVE_FORMAT
        )
        params = get_func_args_dict(self.convert_image)
        self._convert_image_takes_format: bool = "image_format" in params or any(
            param.kind is param.VAR_KEYWORD for param in params.values()
        )
        if not self._convert_image_takes_format:
            warnings.warn(
                f"{type(self).__name__}.convert_image() does not accept an"
                f" image_format keyword argument. Overriding convert_image()"
                f" without it is deprecated.",
                category=ScrapyDeprecationWarning,
                stacklevel=2,
            )

    @classmethod
    def from_crawler(cls, crawler: Crawler) -> Self:
        return cls(crawler.settings["IMAGES_STORE"], crawler=crawler)

    def _get_store_setting_name(self, name: str) -> str:
        return self._key_for_pipe(
            f"IMAGES_STORE_{name}",
            "ImagesPipeline",
            self.crawler.settings,
        )

    async def file_downloaded(
        self,
        response: Response,
        request: Request,
        info: MediaPipeline.SpiderInfo,
        *,
        item: Any = None,
    ) -> str:
        return await self.image_downloaded(response, request, info, item=item)

    async def image_downloaded(
        self,
        response: Response,
        request: Request,
        info: MediaPipeline.SpiderInfo,
        *,
        item: Any = None,
    ) -> str:
        checksum: str | None = None
        for path, image, buf in self.get_images(response, request, info, item=item):
            if checksum is None:
                buf.seek(0)
                checksum = hashlib.file_digest(
                    buf, self.store.checksum_algorithm
                ).hexdigest()
            width, height = image.size
            content_type = self._Image.MIME.get(image.format or "JPEG", "image/jpeg")
            await ensure_awaitable(
                self.store.persist_file(
                    path,
                    buf,
                    info,
                    meta={"width": width, "height": height},
                    headers={"Content-Type": content_type},
                )
            )
        assert checksum is not None
        return checksum

    def get_images(
        self,
        response: Response,
        request: Request,
        info: MediaPipeline.SpiderInfo,
        *,
        item: Any = None,
    ) -> Iterator[tuple[str, Image.Image, BytesIO]]:
        path = self.file_path(request, response=response, info=info, item=item)
        orig_image = self._Image.open(BytesIO(response.body))
        assert orig_image.format is not None
        image_format = orig_image.format
        transposed_image = self._ImageOps.exif_transpose(orig_image)
        if orig_image.getexif().get(274, 1) not in {2, 3, 4, 5, 6, 7, 8}:
            # exif_transpose() returns a copy without a format even when it
            # does not transpose the image. Restore the format so that
            # convert_image() can tell untouched images apart from
            # transposed ones and reuse the original bytes for the former.
            transposed_image.format = image_format

        width, height = transposed_image.size
        if width < self.min_width or height < self.min_height:
            raise ImageException(
                "Image too small "
                f"({width}x{height} < "
                f"{self.min_width}x{self.min_height})"
            )

        image, buf = self._convert_image(
            transposed_image,
            image_format=image_format,
            response_body=BytesIO(response.body),
        )
        yield path, image, buf

        for thumb_id, size in self.thumbs.items():
            thumb_path = self.thumb_path(
                request, thumb_id, response=response, info=info, item=item
            )
            thumb_image, thumb_buf = self._convert_image(
                image, size, image_format=image_format, response_body=buf
            )
            yield thumb_path, thumb_image, thumb_buf

    def _convert_image(
        self,
        image: Image.Image,
        size: tuple[int, int] | None = None,
        *,
        image_format: str,
        response_body: BytesIO,
    ) -> tuple[Image.Image, BytesIO]:
        if self._convert_image_takes_format:
            return self.convert_image(
                image, size, image_format=image_format, response_body=response_body
            )
        return self.convert_image(image, size, response_body=response_body)

    def convert_image(
        self,
        image: Image.Image,
        size: tuple[int, int] | None = None,
        *,
        image_format: str | None = None,
        response_body: BytesIO,
    ) -> tuple[Image.Image, BytesIO]:
        if image_format is None:
            warnings.warn(
                f"Calling {type(self).__name__}.convert_image() without an"
                f" image_format keyword argument is deprecated.",
                category=ScrapyDeprecationWarning,
                stacklevel=2,
            )
            image_format = image.format
        if self.preserve_format and image_format is not None:
            target_format = image_format
        else:
            target_format = "JPEG"
        if target_format == "JPEG":
            if image_format in {"PNG", "WEBP"} and image.mode == "RGBA":
                background = self._Image.new("RGBA", image.size, (255, 255, 255))
                background.paste(image, image)
                image = background.convert("RGB")
            elif image.mode == "P":
                image = image.convert("RGBA")
                background = self._Image.new("RGBA", image.size, (255, 255, 255))
                background.paste(image, image)
                image = background.convert("RGB")
            elif image.mode != "RGB":
                image = image.convert("RGB")

        if size:
            image = image.copy()
            resampling_filter = self._Image.Resampling.LANCZOS
            image.thumbnail(size, resampling_filter)
        elif target_format == image_format == image.format:
            # The image still has its original format, so it was neither
            # transposed nor converted to another mode and the original
            # bytes can be reused without re-encoding.
            return image, response_body

        buf = BytesIO()
        image.save(buf, target_format)
        image.format = target_format
        return image, buf

    def get_media_requests(
        self, item: Any, info: MediaPipeline.SpiderInfo
    ) -> list[Request]:
        urls = ItemAdapter(item).get(self.images_urls_field, [])
        if not isinstance(urls, list):
            raise TypeError(
                f"{self.images_urls_field} must be a list of URLs, got {type(urls).__name__}. "
            )
        return [Request(u, callback=NO_CALLBACK) for u in urls]

    def item_completed(
        self, results: list[FileInfoOrError], item: Any, info: MediaPipeline.SpiderInfo
    ) -> Any:
        with suppress(KeyError):
            ItemAdapter(item)[self.images_result_field] = [x for ok, x in results if ok]
        return item

    def file_path(
        self,
        request: Request,
        response: Response | None = None,
        info: MediaPipeline.SpiderInfo | None = None,
        *,
        item: Any = None,
    ) -> str:
        image_guid = hashlib.sha1(request.url.encode()).hexdigest()  # noqa: S324
        ext = "" if self.preserve_format else ".jpg"
        return f"full/{image_guid}{ext}"

    def thumb_path(
        self,
        request: Request,
        thumb_id: str,
        response: Response | None = None,
        info: MediaPipeline.SpiderInfo | None = None,
        *,
        item: Any = None,
    ) -> str:
        thumb_guid = hashlib.sha1(request.url.encode()).hexdigest()  # noqa: S324
        ext = "" if self.preserve_format else ".jpg"
        return f"thumbs/{thumb_id}/{thumb_guid}{ext}"
