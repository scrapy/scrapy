from __future__ import annotations

import dataclasses
import hashlib
import io
import random
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
from typing import Any
from unittest import mock

import attr
import pytest
from itemadapter import ItemAdapter

from scrapy.exceptions import NotConfigured, ScrapyDeprecationWarning
from scrapy.http import Request, Response
from scrapy.item import Field, Item
from scrapy.pipelines.files import FilesPipeline, GCSFilesStore, S3FilesStore
from scrapy.pipelines.images import ImageException, ImagesPipeline
from scrapy.utils.misc import build_from_crawler
from scrapy.utils.test import get_crawler
from tests.test_pipeline_files import CrawlerAwareStore
from tests.utils.cloud import mock_google_cloud_storage
from tests.utils.decorators import coroutine_test
from tests.utils.media_pipelines import DUMMY_SPIDER_INFO

try:
    from PIL import Image
except ImportError:
    pytest.skip(
        "Missing Python Imaging Library, install https://pypi.org/pypi/Pillow",
        allow_module_level=True,
    )
else:
    encoders = {"jpeg_encoder", "jpeg_decoder"}
    if not encoders.issubset(set(Image.core.__dict__)):  # type: ignore[attr-defined]
        pytest.skip("Missing JPEG encoders", allow_module_level=True)


class TestImagesPipeline:
    def setup_method(self):
        self.tempdir = mkdtemp()
        crawler = get_crawler(None, {"IMAGES_STORE": self.tempdir})
        self.pipeline = build_from_crawler(ImagesPipeline, crawler)

    def teardown_method(self):
        rmtree(self.tempdir)

    def test_missing_pillow(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "PIL", None)
        with pytest.raises(NotConfigured, match=r"requires the Scrapy\[images\] extra"):
            ImagesPipeline(self.tempdir, crawler=get_crawler())

    def test_file_path(self):
        file_path = self.pipeline.file_path
        assert (
            file_path(Request("https://dev.mydeco.com/mydeco.gif"))
            == "full/3fd165099d8e71b8a48b2683946e64dbfad8b52d.jpg"
        )
        assert (
            file_path(
                Request(
                    "http://www.maddiebrown.co.uk///catalogue-items//image_54642_12175_95307.jpg"
                )
            )
            == "full/0ffcd85d563bca45e2f90becd0ca737bc58a00b2.jpg"
        )
        assert (
            file_path(
                Request("https://dev.mydeco.com/two/dirs/with%20spaces%2Bsigns.gif")
            )
            == "full/b250e3a74fff2e4703e310048a5b13eba79379d2.jpg"
        )
        assert (
            file_path(
                Request(
                    "http://www.dfsonline.co.uk/get_prod_image.php?img=status_0907_mdm.jpg"
                )
            )
            == "full/4507be485f38b0da8a0be9eb2e1dfab8a19223f2.jpg"
        )
        assert (
            file_path(Request("http://www.dorma.co.uk/images/product_details/2532/"))
            == "full/97ee6f8a46cbbb418ea91502fd24176865cf39b2.jpg"
        )
        assert (
            file_path(Request("http://www.dorma.co.uk/images/product_details/2532"))
            == "full/244e0dd7d96a3b7b01f54eded250c9e272577aa1.jpg"
        )
        assert (
            file_path(
                Request("http://www.dorma.co.uk/images/product_details/2532"),
                response=Response("http://www.dorma.co.uk/images/product_details/2532"),
                info=DUMMY_SPIDER_INFO,
            )
            == "full/244e0dd7d96a3b7b01f54eded250c9e272577aa1.jpg"
        )

    def test_file_path_preserve_format(self):
        pipeline = build_from_crawler(
            ImagesPipeline,
            get_crawler(
                None, {"IMAGES_STORE": self.tempdir, "IMAGES_PRESERVE_FORMAT": True}
            ),
        )
        assert (
            pipeline.file_path(Request("https://dev.mydeco.com/mydeco.gif"))
            == "full/3fd165099d8e71b8a48b2683946e64dbfad8b52d"
        )
        assert (
            pipeline.thumb_path(Request("https://dev.mydeco.com/mydeco.gif"), "50")
            == "thumbs/50/3fd165099d8e71b8a48b2683946e64dbfad8b52d"
        )

    def test_thumbnail_name(self):
        thumb_path = self.pipeline.thumb_path
        name = "50"
        assert (
            thumb_path(Request("file:///tmp/foo.jpg"), name)
            == "thumbs/50/38a86208c36e59d4404db9e37ce04be863ef0335.jpg"
        )
        assert (
            thumb_path(Request("file://foo.png"), name)
            == "thumbs/50/3f7f26a0132d8c3df6b56f0691b89083df00d62a.jpg"
        )
        assert (
            thumb_path(Request("file:///tmp/foo"), name)
            == "thumbs/50/0329ad83ebb8e93ea7c7906d46e9ed55f7349a50.jpg"
        )
        assert (
            thumb_path(Request("file:///tmp/some.name/foo"), name)
            == "thumbs/50/850233df65a5b83361798f532f1fc549cd13cbe9.jpg"
        )
        assert (
            thumb_path(
                Request("file:///tmp/some.name/foo"),
                name,
                response=Response("file:///tmp/some.name/foo"),
                info=DUMMY_SPIDER_INFO,
            )
            == "thumbs/50/850233df65a5b83361798f532f1fc549cd13cbe9.jpg"
        )

    def test_thumbnail_name_from_item(self):
        """
        Custom thumbnail name based on item data, overriding default implementation
        """

        class CustomImagesPipeline(ImagesPipeline):
            def thumb_path(
                self, request, thumb_id, response=None, info=None, item=None
            ) -> str:
                return f"thumb/{thumb_id}/{item.get('path')}"

        thumb_path = build_from_crawler(
            CustomImagesPipeline, get_crawler(None, {"IMAGES_STORE": self.tempdir})
        ).thumb_path
        item = {"path": "path-to-store-file"}
        request = Request("http://example.com")
        assert (
            thumb_path(request, "small", item=item) == "thumb/small/path-to-store-file"
        )

    def test_get_images_exception(self):
        self.pipeline.min_width = 100
        self.pipeline.min_height = 100

        _, buf1 = _create_image("JPEG", "RGB", (50, 50), (0, 0, 0))
        _, buf2 = _create_image("JPEG", "RGB", (150, 50), (0, 0, 0))
        _, buf3 = _create_image("JPEG", "RGB", (50, 150), (0, 0, 0))

        resp1 = Response(url="https://dev.mydeco.com/mydeco.gif", body=buf1.getvalue())
        resp2 = Response(url="https://dev.mydeco.com/mydeco.gif", body=buf2.getvalue())
        resp3 = Response(url="https://dev.mydeco.com/mydeco.gif", body=buf3.getvalue())
        req = Request(url="https://dev.mydeco.com/mydeco.gif")

        with pytest.raises(ImageException):
            next(
                self.pipeline.get_images(
                    response=resp1, request=req, info=DUMMY_SPIDER_INFO
                )
            )
        with pytest.raises(ImageException):
            next(
                self.pipeline.get_images(
                    response=resp2, request=req, info=DUMMY_SPIDER_INFO
                )
            )
        with pytest.raises(ImageException):
            next(
                self.pipeline.get_images(
                    response=resp3, request=req, info=DUMMY_SPIDER_INFO
                )
            )

    def test_get_images(self):
        self.pipeline.min_width = 0
        self.pipeline.min_height = 0
        self.pipeline.thumbs = {"small": (20, 20)}

        orig_im, buf = _create_image("JPEG", "RGB", (50, 50), (0, 0, 0))
        _, orig_thumb_buf = _create_image("JPEG", "RGB", (20, 20), (0, 0, 0))
        resp = Response(url="https://dev.mydeco.com/mydeco.gif", body=buf.getvalue())
        req = Request(url="https://dev.mydeco.com/mydeco.gif")

        get_images_gen = self.pipeline.get_images(
            response=resp, request=req, info=DUMMY_SPIDER_INFO
        )

        path, new_im, new_buf = next(get_images_gen)
        assert path == "full/3fd165099d8e71b8a48b2683946e64dbfad8b52d.jpg"
        assert orig_im.copy() == new_im
        assert buf.getvalue() == new_buf.getvalue()

        thumb_path, _, thumb_buf = next(get_images_gen)
        assert thumb_path == "thumbs/small/3fd165099d8e71b8a48b2683946e64dbfad8b52d.jpg"
        assert orig_thumb_buf.getvalue() == thumb_buf.getvalue()

    def test_get_images_convert_image_without_image_format(self):
        class OldImagesPipeline(ImagesPipeline):
            def convert_image(self, image, size=None, *, response_body):  # type: ignore[override]
                return super().convert_image(image, size, response_body=response_body)

        crawler = get_crawler(None, {"IMAGES_STORE": self.tempdir})
        with pytest.warns(ScrapyDeprecationWarning, match="Overriding convert_image"):
            pipeline = build_from_crawler(OldImagesPipeline, crawler)
        _, buf = _create_image("JPEG", "RGB", (50, 50), (0, 0, 0))
        resp = Response(url="https://example.com/image.jpg", body=buf.getvalue())
        req = Request(url="https://example.com/image.jpg")
        with pytest.warns(ScrapyDeprecationWarning, match="without an image_format"):
            _, image, _ = next(
                pipeline.get_images(response=resp, request=req, info=DUMMY_SPIDER_INFO)
            )
        assert image.format == "JPEG"

    def test_get_transposed_images(self):
        orig_im = Image.new("RGB", (2, 2), (0, 0, 0))
        orig_im.putpixel((1, 1), (255, 0, 0))
        exif = orig_im.getexif()
        exif[274] = 3
        buf = io.BytesIO()
        orig_im.save(buf, "PNG", exif=exif)
        buf.seek(0)

        resp = Response(url="https://dev.mydeco.com/mydeco.gif", body=buf.getvalue())
        req = Request(url="https://dev.mydeco.com/mydeco.gif")

        get_images_gen = self.pipeline.get_images(
            response=resp, request=req, info=DUMMY_SPIDER_INFO
        )

        path, new_im, _ = next(get_images_gen)
        assert path == "full/3fd165099d8e71b8a48b2683946e64dbfad8b52d.jpg"
        assert new_im.getpixel((0, 0)) == (255, 0, 0)

    @pytest.mark.parametrize("mode", ["CMYK", "L"])
    def test_get_images_converted_jpeg_is_stored_converted(self, mode):
        _, buf = _create_image("JPEG", mode, (40, 20), 0)
        url = "https://example.com/image.jpg"
        resp = Response(url=url, body=buf.getvalue())

        _, image, new_buf = next(
            self.pipeline.get_images(
                response=resp, request=Request(url=url), info=DUMMY_SPIDER_INFO
            )
        )

        assert image.mode == "RGB"
        stored = Image.open(io.BytesIO(new_buf.getvalue()))
        assert stored.mode == "RGB"
        assert stored.size == (40, 20)
        assert new_buf.getvalue() != buf.getvalue()

    def test_get_images_exif_rotated_jpeg_is_stored_rotated(self):
        orig_im = Image.new("RGB", (40, 20), (0, 0, 0))
        exif = orig_im.getexif()
        exif[274] = 6
        buf = io.BytesIO()
        orig_im.save(buf, "JPEG", exif=exif)
        url = "https://example.com/image.jpg"
        resp = Response(url=url, body=buf.getvalue())

        _, image, new_buf = next(
            self.pipeline.get_images(
                response=resp, request=Request(url=url), info=DUMMY_SPIDER_INFO
            )
        )

        assert image.size == (20, 40)
        stored = Image.open(io.BytesIO(new_buf.getvalue()))
        assert stored.mode == "RGB"
        assert stored.size == (20, 40)

    def test_get_images_transposed_png_preserve_format(self):
        pipeline = build_from_crawler(
            ImagesPipeline,
            get_crawler(
                None, {"IMAGES_STORE": self.tempdir, "IMAGES_PRESERVE_FORMAT": True}
            ),
        )
        orig_im = Image.new("RGB", (2, 2), (0, 0, 0))
        orig_im.putpixel((1, 1), (255, 0, 0))
        exif = orig_im.getexif()
        exif[274] = 3
        buf = io.BytesIO()
        orig_im.save(buf, "PNG", exif=exif)
        url = "https://example.com/image.png"
        resp = Response(url=url, body=buf.getvalue())

        _, _, new_buf = next(
            pipeline.get_images(
                response=resp, request=Request(url=url), info=DUMMY_SPIDER_INFO
            )
        )

        stored = Image.open(io.BytesIO(new_buf.getvalue()))
        assert stored.format == "PNG"
        assert stored.getpixel((0, 0)) == (255, 0, 0)

    @coroutine_test
    async def test_image_downloaded(self) -> None:
        """The image and its thumbnails are stored, and the checksum of the
        full-size image is returned."""
        self.pipeline.thumbs = {"small": (20, 20)}
        _, buf = _create_image("JPEG", "RGB", (50, 50), (0, 0, 0))
        url = "https://dev.mydeco.com/mydeco.gif"
        response = Response(url=url, body=buf.getvalue())

        checksum = await self.pipeline.image_downloaded(
            response, Request(url=url), DUMMY_SPIDER_INFO
        )

        buf.seek(0)
        assert checksum == hashlib.file_digest(buf, "md5").hexdigest()
        name = "3fd165099d8e71b8a48b2683946e64dbfad8b52d.jpg"
        assert Path(self.tempdir, "full", name).read_bytes() == buf.getvalue()
        assert Path(self.tempdir, "thumbs", "small", name).exists()

    @coroutine_test
    async def test_image_downloaded_checksum_algorithm(self) -> None:
        crawler = get_crawler(settings_dict={"IMAGES_CHECKSUM_ALGORITHM": "sha256"})
        pipeline = ImagesPipeline(self.tempdir, crawler=crawler)
        _, buf = _create_image("JPEG", "RGB", (50, 50), (0, 0, 0))
        url = "https://dev.mydeco.com/mydeco.gif"
        response = Response(url=url, body=buf.getvalue())

        checksum = await pipeline.image_downloaded(
            response, Request(url=url), DUMMY_SPIDER_INFO
        )

        assert checksum == hashlib.sha256(buf.getvalue()).hexdigest()

    def test_convert_image_preserve_format(self):
        pipeline = build_from_crawler(
            ImagesPipeline,
            get_crawler(
                None, {"IMAGES_STORE": self.tempdir, "IMAGES_PRESERVE_FORMAT": True}
            ),
        )

        SIZE = (100, 100)
        COLOUR = (0, 127, 255, 50)
        im, buf = _create_image("PNG", "RGBA", SIZE, COLOUR)

        converted, converted_buf = pipeline.convert_image(
            im, image_format="PNG", response_body=buf
        )
        assert converted.mode == "RGBA"
        assert converted.format == "PNG"
        # the original bytes are reused, no re-encoding happens
        assert converted_buf == buf

        thumbnail, thumbnail_buf = pipeline.convert_image(
            converted,
            size=(10, 25),
            image_format="PNG",
            response_body=converted_buf,
        )
        assert thumbnail.mode == "RGBA"
        assert thumbnail.format == "PNG"
        assert thumbnail.size == (10, 10)
        assert Image.open(thumbnail_buf).format == "PNG"

    @coroutine_test
    async def test_image_downloaded_preserve_format(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pipeline = build_from_crawler(
            ImagesPipeline,
            get_crawler(
                None, {"IMAGES_STORE": self.tempdir, "IMAGES_PRESERVE_FORMAT": True}
            ),
        )
        pipeline.thumbs = {"small": (20, 20)}
        _, buf = _create_image("PNG", "RGBA", (50, 50), (0, 127, 255, 50))
        url = "https://dev.mydeco.com/mydeco.gif"
        response = Response(url=url, body=buf.getvalue())

        persisted = []
        monkeypatch.setattr(
            pipeline.store,
            "persist_file",
            lambda path, b, info, meta=None, headers=None: persisted.append(
                (path, b.getvalue(), headers)
            ),
        )

        await pipeline.image_downloaded(response, Request(url=url), DUMMY_SPIDER_INFO)

        assert len(persisted) == 2
        full_path, full_bytes, full_headers = persisted[0]
        assert full_path == "full/3fd165099d8e71b8a48b2683946e64dbfad8b52d"
        assert full_bytes == buf.getvalue()
        assert full_headers == {"Content-Type": "image/png"}

        _, thumb_bytes, thumb_headers = persisted[1]
        assert Image.open(io.BytesIO(thumb_bytes)).format == "PNG"
        assert thumb_headers == {"Content-Type": "image/png"}

    def test_convert_image(self):
        SIZE = (100, 100)
        # straight forward case: RGB and JPEG
        COLOUR: tuple[int, ...] = (0, 127, 255)
        im, buf = _create_image("JPEG", "RGB", SIZE, COLOUR)
        converted, converted_buf = self.pipeline.convert_image(
            im, image_format="JPEG", response_body=buf
        )
        assert converted.mode == "RGB"
        assert converted.getcolors() == [(10000, COLOUR)]
        # check that we don't convert JPEGs again
        assert converted_buf == buf

        # check that thumbnail keep image ratio
        thumbnail, _ = self.pipeline.convert_image(
            converted, size=(10, 25), image_format="JPEG", response_body=converted_buf
        )
        assert thumbnail.mode == "RGB"
        assert thumbnail.size == (10, 10)

        # transparency case: RGBA and PNG
        COLOUR = (0, 127, 255, 50)
        im, buf = _create_image("PNG", "RGBA", SIZE, COLOUR)
        converted, _ = self.pipeline.convert_image(
            im, image_format="PNG", response_body=buf
        )
        assert converted.mode == "RGB"
        assert converted.getcolors() == [(10000, (205, 230, 255))]

        # transparency case with palette: P and PNG
        COLOUR = (0, 127, 255, 50)
        im, buf = _create_image("PNG", "RGBA", SIZE, COLOUR)
        im = im.convert("P")
        converted, _ = self.pipeline.convert_image(
            im, image_format="PNG", response_body=buf
        )
        assert converted.mode == "RGB"
        assert converted.getcolors() == [(10000, (205, 230, 255))]

        # grayscale case: L and PNG
        im, buf = _create_image("PNG", "L", SIZE, 128)
        converted, _ = self.pipeline.convert_image(
            im, image_format="PNG", response_body=buf
        )
        assert converted.mode == "RGB"
        assert converted.getcolors() == [(10000, (128, 128, 128))]

    def test_convert_image_without_image_format(self):
        im, buf = _create_image("PNG", "RGBA", (100, 100), (0, 127, 255, 50))
        with pytest.warns(ScrapyDeprecationWarning, match="without an image_format"):
            converted, _ = self.pipeline.convert_image(im, response_body=buf)
        # The format of the image is used, so transparency becomes white.
        assert converted.mode == "RGB"
        assert converted.getcolors() == [(10000, (205, 230, 255))]

    @pytest.mark.parametrize(
        "bad_type",
        [
            "http://example.com/file.jpg",
            ("http://example.com/file.jpg",),
            {"url": "http://example.com/file.jpg"},
            123,
            None,
        ],
    )
    def test_rejects_non_list_image_urls(self, tmp_path, bad_type):
        pipeline = build_from_crawler(
            ImagesPipeline, get_crawler(None, {"IMAGES_STORE": str(tmp_path)})
        )
        item = ImagesPipelineTestItem()
        item["image_urls"] = bad_type

        with pytest.raises(TypeError, match="image_urls must be a list of URLs"):
            list(pipeline.get_media_requests(item, DUMMY_SPIDER_INFO))


class TestImagesPipelineFieldsMixin(ABC):
    @property
    @abstractmethod
    def item_class(self) -> Any:
        raise NotImplementedError

    def test_item_fields_default(self):
        url = "http://www.example.com/images/1.jpg"
        item = self.item_class(name="item1", image_urls=[url])
        pipeline = build_from_crawler(
            ImagesPipeline, get_crawler(None, {"IMAGES_STORE": "s3://example/images/"})
        )
        requests = list(pipeline.get_media_requests(item, DUMMY_SPIDER_INFO))
        assert requests[0].url == url
        results: Any = [(True, {"url": url})]
        item = pipeline.item_completed(results, item, DUMMY_SPIDER_INFO)
        images = ItemAdapter(item).get("images")
        assert images == [results[0][1]]
        assert isinstance(item, self.item_class)

    def test_item_fields_override_settings(self):
        url = "http://www.example.com/images/1.jpg"
        item = self.item_class(name="item1", custom_image_urls=[url])
        pipeline = build_from_crawler(
            ImagesPipeline,
            get_crawler(
                None,
                {
                    "IMAGES_STORE": "s3://example/images/",
                    "IMAGES_URLS_FIELD": "custom_image_urls",
                    "IMAGES_RESULT_FIELD": "custom_images",
                },
            ),
        )
        requests = list(pipeline.get_media_requests(item, DUMMY_SPIDER_INFO))
        assert requests[0].url == url
        results: Any = [(True, {"url": url})]
        item = pipeline.item_completed(results, item, DUMMY_SPIDER_INFO)
        custom_images = ItemAdapter(item).get("custom_images")
        assert custom_images == [results[0][1]]
        assert isinstance(item, self.item_class)


class TestImagesPipelineFieldsDict(TestImagesPipelineFieldsMixin):
    item_class = dict


class ImagesPipelineTestItem(Item):
    name = Field()
    # default fields
    image_urls = Field()
    images = Field()
    # overridden fields
    custom_image_urls = Field()
    custom_images = Field()


class TestImagesPipelineFieldsItem(TestImagesPipelineFieldsMixin):
    item_class = ImagesPipelineTestItem


@dataclasses.dataclass
class ImagesPipelineTestDataClass:
    name: str
    # default fields
    image_urls: list[str] = dataclasses.field(default_factory=list)
    images: list[dict[str, str]] = dataclasses.field(default_factory=list)
    # overridden fields
    custom_image_urls: list[str] = dataclasses.field(default_factory=list)
    custom_images: list[dict[str, str]] = dataclasses.field(default_factory=list)


class TestImagesPipelineFieldsDataClass(TestImagesPipelineFieldsMixin):
    item_class = ImagesPipelineTestDataClass


@attr.s
class ImagesPipelineTestAttrsItem:
    name = attr.ib(default="")
    # default fields
    image_urls: list[str] = attr.ib(factory=list)
    images: list[dict[str, str]] = attr.ib(factory=list)
    # overridden fields
    custom_image_urls: list[str] = attr.ib(factory=list)
    custom_images: list[dict[str, str]] = attr.ib(factory=list)


class TestImagesPipelineFieldsAttrsItem(TestImagesPipelineFieldsMixin):
    item_class = ImagesPipelineTestAttrsItem


class TestImagesPipelineCustomSettings:
    img_cls_attribute_names = [
        # Pipeline attribute names with corresponding setting names.
        ("EXPIRES", "IMAGES_EXPIRES"),
        ("MIN_WIDTH", "IMAGES_MIN_WIDTH"),
        ("MIN_HEIGHT", "IMAGES_MIN_HEIGHT"),
        ("IMAGES_URLS_FIELD", "IMAGES_URLS_FIELD"),
        ("IMAGES_RESULT_FIELD", "IMAGES_RESULT_FIELD"),
        ("THUMBS", "IMAGES_THUMBS"),
    ]

    # This should match what is defined in ImagesPipeline.
    default_pipeline_settings = {
        "MIN_WIDTH": 0,
        "MIN_HEIGHT": 0,
        "EXPIRES": 90,
        "THUMBS": {},
        "IMAGES_URLS_FIELD": "image_urls",
        "IMAGES_RESULT_FIELD": "images",
    }

    def _generate_fake_settings(
        self, tmp_path: Path, prefix: str | None = None
    ) -> dict[str, Any]:
        """
        :param prefix: string for setting keys
        :return: dictionary of image pipeline settings
        """

        def random_string() -> str:
            return "".join([chr(random.randint(97, 123)) for _ in range(10)])

        settings = {
            "IMAGES_EXPIRES": random.randint(100, 1000),
            "IMAGES_STORE": tmp_path,
            "IMAGES_RESULT_FIELD": random_string(),
            "IMAGES_URLS_FIELD": random_string(),
            "IMAGES_MIN_WIDTH": random.randint(1, 1000),
            "IMAGES_MIN_HEIGHT": random.randint(1, 1000),
            "IMAGES_THUMBS": {
                "small": (random.randint(1, 1000), random.randint(1, 1000)),
                "big": (random.randint(1, 1000), random.randint(1, 1000)),
            },
        }
        if not prefix:
            return settings

        return {
            prefix.upper() + "_" + k if k != "IMAGES_STORE" else k: v
            for k, v in settings.items()
        }

    def _generate_fake_pipeline_subclass(self) -> type[ImagesPipeline]:
        """
        :return: ImagePipeline class will all uppercase attributes set.
        """

        class UserDefinedImagePipeline(ImagesPipeline):
            # Values should be in different range than fake_settings.
            MIN_WIDTH = random.randint(1000, 2000)
            MIN_HEIGHT = random.randint(1000, 2000)
            THUMBS = {
                "small": (random.randint(1000, 2000), random.randint(1000, 2000)),
                "big": (random.randint(1000, 2000), random.randint(1000, 2000)),
            }
            EXPIRES = random.randint(1000, 2000)
            IMAGES_URLS_FIELD = "field_one"
            IMAGES_RESULT_FIELD = "field_two"

        return UserDefinedImagePipeline

    def test_different_settings_for_different_instances(self, tmp_path):
        """
        If there are two instances of ImagesPipeline class with different settings, they should
        have different settings.
        """
        custom_settings = self._generate_fake_settings(tmp_path)
        default_sts_pipe = build_from_crawler(
            ImagesPipeline, get_crawler(None, {"IMAGES_STORE": tmp_path})
        )
        user_sts_pipe = build_from_crawler(
            ImagesPipeline, get_crawler(None, custom_settings)
        )
        for pipe_attr, settings_attr in self.img_cls_attribute_names:
            expected_default_value = self.default_pipeline_settings.get(pipe_attr)
            custom_value = custom_settings.get(settings_attr)
            assert expected_default_value != custom_value
            assert (
                getattr(default_sts_pipe, pipe_attr.lower()) == expected_default_value
            )
            assert getattr(user_sts_pipe, pipe_attr.lower()) == custom_value

    def test_subclass_attrs_preserved_default_settings(self, tmp_path):
        """
        If image settings are not defined at all subclass of ImagePipeline takes values
        from class attributes.
        """
        pipeline_cls = self._generate_fake_pipeline_subclass()
        pipeline = build_from_crawler(
            pipeline_cls, get_crawler(None, {"IMAGES_STORE": tmp_path})
        )
        for pipe_attr, _ in self.img_cls_attribute_names:
            # Instance attribute (lowercase) must be equal to class attribute (uppercase).
            attr_value = getattr(pipeline, pipe_attr.lower())
            assert attr_value != self.default_pipeline_settings[pipe_attr]
            assert attr_value == getattr(pipeline, pipe_attr)

    def test_subclass_attrs_preserved_custom_settings(self, tmp_path):
        """
        If image settings are defined but they are not defined for subclass default
        values taken from settings should be preserved.
        """
        pipeline_cls = self._generate_fake_pipeline_subclass()
        settings = self._generate_fake_settings(tmp_path)
        pipeline = build_from_crawler(pipeline_cls, get_crawler(None, settings))
        for pipe_attr, settings_attr in self.img_cls_attribute_names:
            # Instance attribute (lowercase) must be equal to
            # value defined in settings.
            value = getattr(pipeline, pipe_attr.lower())
            assert value != self.default_pipeline_settings[pipe_attr]
            setings_value = settings.get(settings_attr)
            assert value == setings_value

    def test_no_custom_settings_for_subclasses(self, tmp_path):
        """
        If there are no settings for subclass and no subclass attributes, pipeline should use
        attributes of base class.
        """

        class UserDefinedImagePipeline(ImagesPipeline):
            pass

        user_pipeline = build_from_crawler(
            UserDefinedImagePipeline, get_crawler(None, {"IMAGES_STORE": tmp_path})
        )
        for pipe_attr, _ in self.img_cls_attribute_names:
            # Values from settings for custom pipeline should be set on pipeline instance.
            custom_value = self.default_pipeline_settings.get(pipe_attr.upper())
            assert getattr(user_pipeline, pipe_attr.lower()) == custom_value

    def test_custom_settings_for_subclasses(self, tmp_path):
        """
        If there are custom settings for subclass and NO class attributes, pipeline should use custom
        settings.
        """

        class UserDefinedImagePipeline(ImagesPipeline):
            pass

        prefix = UserDefinedImagePipeline.__name__.upper()
        settings = self._generate_fake_settings(tmp_path, prefix=prefix)
        user_pipeline = build_from_crawler(
            UserDefinedImagePipeline, get_crawler(None, settings)
        )
        for pipe_attr, settings_attr in self.img_cls_attribute_names:
            # Values from settings for custom pipeline should be set on pipeline instance.
            custom_value = settings.get(prefix + "_" + settings_attr)
            assert custom_value != self.default_pipeline_settings[pipe_attr]
            assert getattr(user_pipeline, pipe_attr.lower()) == custom_value

    def test_custom_settings_and_class_attrs_for_subclasses(self, tmp_path):
        """
        If there are custom settings for subclass AND class attributes
        setting keys are preferred and override attributes.
        """
        pipeline_cls = self._generate_fake_pipeline_subclass()
        prefix = pipeline_cls.__name__.upper()
        settings = self._generate_fake_settings(tmp_path, prefix=prefix)
        user_pipeline = build_from_crawler(pipeline_cls, get_crawler(None, settings))
        for pipe_attr, settings_attr in self.img_cls_attribute_names:
            custom_value = settings.get(prefix + "_" + settings_attr)
            assert custom_value != self.default_pipeline_settings[pipe_attr]
            assert getattr(user_pipeline, pipe_attr.lower()) == custom_value

    def test_cls_attrs_with_DEFAULT_prefix(self, tmp_path):
        class UserDefinedImagePipeline(ImagesPipeline):
            DEFAULT_IMAGES_URLS_FIELD = "something"
            DEFAULT_IMAGES_RESULT_FIELD = "something_else"

        pipeline = build_from_crawler(
            UserDefinedImagePipeline, get_crawler(None, {"IMAGES_STORE": tmp_path})
        )
        assert (
            pipeline.images_result_field
            == UserDefinedImagePipeline.DEFAULT_IMAGES_RESULT_FIELD
        )
        assert (
            pipeline.images_urls_field
            == UserDefinedImagePipeline.DEFAULT_IMAGES_URLS_FIELD
        )

    def test_user_defined_subclass_default_key_names(self, tmp_path):
        """Test situation when user defines subclass of ImagePipeline,
        but uses attribute names for default pipeline (without prefixing
        them with pipeline class name).
        """
        settings = self._generate_fake_settings(tmp_path)

        class UserPipe(ImagesPipeline):
            pass

        pipeline_cls = build_from_crawler(UserPipe, get_crawler(None, settings))

        for pipe_attr, settings_attr in self.img_cls_attribute_names:
            expected_value = settings.get(settings_attr)
            assert getattr(pipeline_cls, pipe_attr.lower()) == expected_value

    def test_media_storages_setting_name(self):
        crawler = get_crawler(
            None,
            {
                "IMAGES_STORE": "mystore://example.com/",
                "MEDIA_STORAGES": {
                    "mystore": "tests.test_pipeline_files.CrawlerAwareStore"
                },
            },
        )
        store = build_from_crawler(ImagesPipeline, crawler).store
        assert isinstance(store, CrawlerAwareStore)
        assert store.acl_setting == "IMAGES_STORE_S3_ACL"

    @pytest.mark.requires_botocore
    def test_images_store_s3_acl_setting_used(self):
        crawler = get_crawler(
            None,
            {
                "FILES_STORE": "s3://bucket/files/",
                "IMAGES_STORE": "s3://bucket/images/",
                "FILES_STORE_S3_ACL": "private",
                "IMAGES_STORE_S3_ACL": "public-read",
            },
        )

        files_store = build_from_crawler(FilesPipeline, crawler).store
        images_store = build_from_crawler(ImagesPipeline, crawler).store
        assert isinstance(files_store, S3FilesStore)
        assert isinstance(images_store, S3FilesStore)
        assert files_store.POLICY == "private"
        assert images_store.POLICY == "public-read"
        assert S3FilesStore.POLICY == "private"

    def test_images_store_gcs_acl_setting_used(self):
        pytest.importorskip("google.cloud.storage")

        client_mock, bucket_mock, _ = mock_google_cloud_storage()
        bucket_mock.test_iam_permissions.return_value = [
            "storage.objects.get",
            "storage.objects.create",
        ]
        crawler = get_crawler(
            None,
            {
                "FILES_STORE": "gs://bucket/files/",
                "IMAGES_STORE": "gs://bucket/images/",
                "FILES_STORE_GCS_ACL": "",
                "IMAGES_STORE_GCS_ACL": "authenticatedRead",
            },
        )

        with mock.patch("google.cloud.storage.Client", return_value=client_mock):
            files_store = build_from_crawler(FilesPipeline, crawler).store
            images_store = build_from_crawler(ImagesPipeline, crawler).store
        assert isinstance(files_store, GCSFilesStore)
        assert isinstance(images_store, GCSFilesStore)
        assert files_store.POLICY is None
        assert images_store.POLICY == "authenticatedRead"
        assert GCSFilesStore.POLICY is None


def _create_image(format_: str, *a: Any, **kw: Any) -> tuple[Image.Image, io.BytesIO]:
    buf = io.BytesIO()
    Image.new(*a, **kw).save(buf, format_)
    buf.seek(0)
    return Image.open(buf), buf
